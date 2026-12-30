"""Smart-Defaults recommendation engine route.

Single heavy route that analyses live market + wallet state and
returns recommended configuration values. Helpers for standalone
price/orderbook fetches live here since smart-defaults is their
only non-blueprint caller (the /api/price and /api/price/tibet
routes in blueprints/market.py call them via api_server.*).
"""

from __future__ import annotations

import hashlib
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP

from flask import Blueprint, jsonify, request

import api_server
import coin_sizing
from amount_utils import format_decimal_plain
from balance_fill import fill_side
from config import cfg
from database import log_event
from ladder_sizing import prepared_sell_ladder_cat_total
from offer_book_policy import derive_bootstrap_plan, derive_offer_book_policy
from super_log import slog

try:
    from api_call_tracker import record as _record_api_call
except Exception:

    def _record_api_call(*args, **kwargs):
        return None


bp = Blueprint("smart_defaults", __name__)


def derive_bootstrap_smart_settings(*, campaign, decision, balances) -> dict:
    """Return the exact Bootstrap plan without consulting Follow capacity."""

    plan = derive_bootstrap_plan(campaign, decision, balances)
    return {
        **plan,
        "market_mode": "bootstrap",
        "follow_capacity_fraction": Decimal("0"),
    }


def _smart_tibet_shock_trigger_pct(min_edge_bps) -> float:
    """Derive the explicit TibetSwap shock cancel trigger for Smart Settings.

    Runtime auto mode uses half of MIN_EDGE_BPS with a 0.50% floor. Smart
    Settings writes the concrete value it just derived so the setup form shows
    the actual defensive-cancel threshold instead of leaving a silent 0/auto.
    """
    try:
        edge_bps = Decimal(str(min_edge_bps or "0"))
    except (InvalidOperation, ValueError, TypeError):
        edge_bps = Decimal("0")
    trigger = max(Decimal("0.50"), edge_bps / Decimal("200"))
    return float(trigger.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _positive_int_or_none(value):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _nonnegative_int_or_none(value):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _cat_prep_units_floor(value) -> int:
    try:
        parsed = Decimal(str(value or "0"))
    except (InvalidOperation, ValueError, TypeError):
        return 0
    if parsed <= 0:
        return 0
    return int(parsed)


def _smart_float(value, default: float = 0.0) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    try:
        import math

        if not math.isfinite(parsed):
            return default
    except Exception:
        pass
    return parsed


def _derive_requote_bps(
    *,
    base_spread_bps,
    competitor_spread_bps,
    regime: str,
    spread_step_mult,
) -> Decimal:
    """Derive the requote threshold without crossing a float boundary."""

    base_spread = Decimal(str(base_spread_bps))
    competitor_spread = Decimal(str(competitor_spread_bps or 0))
    step_multiplier = Decimal(str(spread_step_mult))

    typical_impact = (
        competitor_spread / Decimal("2") if competitor_spread > 0 else Decimal("500")
    )
    requote = max(
        base_spread * Decimal("0.60"),
        typical_impact * Decimal("2"),
    )
    if regime in {"extreme", "volatile"}:
        requote *= Decimal("1.15")

    requote = max(
        base_spread * Decimal("0.55"),
        min(base_spread * Decimal("0.80"), requote),
    )
    requote = max(Decimal("150"), requote)
    if step_multiplier != Decimal("1"):
        requote = max(Decimal("150"), requote * step_multiplier)
    return requote


def _cat_units_for_xch_exact(xch_amount, mid_price: Decimal) -> Decimal:
    """Convert XCH value to CAT units without crossing a float boundary."""

    if type(mid_price) is not Decimal or not mid_price.is_finite() or mid_price <= 0:
        raise ValueError("mid_price must be a finite positive Decimal")
    amount = xch_amount if type(xch_amount) is Decimal else Decimal(str(xch_amount))
    if not amount.is_finite() or amount < 0:
        raise ValueError("xch_amount must be finite and nonnegative")
    return amount / mid_price


def _xch_value_for_cat_exact(cat_amount, mid_price: Decimal) -> Decimal:
    """Convert CAT units to XCH value without crossing a float boundary."""

    if type(mid_price) is not Decimal or not mid_price.is_finite() or mid_price <= 0:
        raise ValueError("mid_price must be a finite positive Decimal")
    amount = cat_amount if type(cat_amount) is Decimal else Decimal(str(cat_amount))
    if not amount.is_finite() or amount < 0:
        raise ValueError("cat_amount must be finite and nonnegative")
    return amount * mid_price


def _sell_ladder_cat_prep_total(
    *,
    mid_price,
    spread_bps,
    min_edge_bps,
    max_sell,
    tier_counts,
    tier_spares,
    tier_sizes_xch,
    headroom_mult,
) -> int:
    """CAT required by prep for the generated sell ladder."""
    return prepared_sell_ladder_cat_total(
        mid_price=mid_price,
        spread_bps=spread_bps,
        min_edge_bps=min_edge_bps,
        max_sell=max_sell,
        tier_counts=tier_counts,
        tier_spares=tier_spares,
        tier_sizes_xch=tier_sizes_xch,
        headroom_mult=headroom_mult,
    )


_SELL_TIERS = ("inner", "mid", "outer", "extreme")


def _refit_sell_sizes_for_spread(
    *,
    mid_price,
    old_spread_bps,
    old_edge_bps,
    new_spread_bps,
    new_edge_bps,
    max_sell,
    tier_counts,
    tier_spares,
    tier_sizes_xch,
    headroom_mult,
    cat_budget,
    min_offer_xch,
):
    """Keep the CAT a sell ladder deploys when its spread is widened.

    Sell tier sizes are XCH amounts requested at each slot's price. Widening
    the spread raises those prices, so the same XCH sizes need fewer CAT and
    the rest of the balance is stranded. Scale the sizes so the prepared CAT
    at the new spread matches the old spread's total, never above
    ``cat_budget``. Returns ``(sizes, old_total, new_total)``: sizes as
    ``Decimal`` XCH, totals as integer CAT base units.
    """

    def _total(sizes, spread_bps, edge_bps):
        return _sell_ladder_cat_prep_total(
            mid_price=mid_price,
            spread_bps=spread_bps,
            min_edge_bps=edge_bps,
            max_sell=max_sell,
            tier_counts=tier_counts,
            tier_spares=tier_spares,
            tier_sizes_xch=sizes,
            headroom_mult=headroom_mult,
        )

    def _dec(value):
        return Decimal(str(value or 0))

    size_step = Decimal("0.0001")
    min_size = _dec(min_offer_xch)
    sizes = {tier: _dec(tier_sizes_xch.get(tier)) for tier in _SELL_TIERS}
    old_total = int(_total(sizes, old_spread_bps, old_edge_bps))
    unscaled_total = int(_total(sizes, new_spread_bps, new_edge_bps))
    target = min(Decimal(old_total), _dec(cat_budget))
    if unscaled_total <= 0 or target <= unscaled_total:
        return sizes, old_total, unscaled_total

    def _scaled(scale):
        return {
            tier: (
                max(min_size, (size * scale).quantize(size_step, ROUND_HALF_UP))
                if size > 0
                else Decimal("0")
            )
            for tier, size in sizes.items()
        }

    lo, hi = Decimal("1"), target / Decimal(unscaled_total)
    best, best_total = sizes, unscaled_total
    candidate = _scaled(hi)
    candidate_total = int(_total(candidate, new_spread_bps, new_edge_bps))
    if candidate_total <= target:
        return candidate, old_total, candidate_total
    for _ in range(30):
        mid = (lo + hi) / 2
        candidate = _scaled(mid)
        candidate_total = int(_total(candidate, new_spread_bps, new_edge_bps))
        if candidate_total <= target:
            lo, best, best_total = mid, candidate, candidate_total
        else:
            hi = mid
    return best, old_total, best_total


def _prep_count_from_budget(
    pool_target_xch: float, coin_size_xch: float, cap: int, minimum: int
) -> int:
    """Return a prep count that fits the budget without forcing big-wallet floors."""
    pool_target_xch = max(0.0, _smart_float(pool_target_xch))
    coin_size_xch = max(0.0001, _smart_float(coin_size_xch, 0.0001))
    cap = max(0, int(cap or 0))
    minimum = max(0, int(minimum or 0))
    if pool_target_xch <= 0 or cap <= 0:
        return 0
    supported = int(pool_target_xch / coin_size_xch)
    if supported <= 0:
        return 0
    count = min(cap, supported)
    return count if count < minimum else max(minimum, count)


def _smart_fee_prep_count(
    avail_xch: float, fee_coin_size_xch: float, fee_pct: float = 0.03
) -> int:
    """Scale fee prep coins down for small wallets.

    The old hard 50-coin cap was fine for large wallets but noisy on a
    single-digit XCH test wallet. This keeps the same large-wallet behavior
    while avoiding dozens of tiny fee coins when capital is intentionally low.
    """
    avail_xch = max(0.0, _smart_float(avail_xch))
    if avail_xch <= 0:
        return 0
    if avail_xch < 3:
        cap, minimum = 10, 2
    elif avail_xch < 10:
        cap, minimum = 20, 2
    elif avail_xch < 25:
        cap, minimum = 30, 5
    else:
        cap, minimum = 50, 5
    return _prep_count_from_budget(
        avail_xch * max(0.0, _smart_float(fee_pct)), fee_coin_size_xch, cap, minimum
    )


def _smart_sniper_pool_pct(avail_xch: float, fills_per_day: float) -> float:
    fills_per_day = _smart_float(fills_per_day)
    if fills_per_day > 10:
        base = 0.07
    elif fills_per_day > 3:
        base = 0.06
    else:
        base = 0.04

    avail_xch = max(0.0, _smart_float(avail_xch))
    if avail_xch < 3:
        return min(base, 0.02)
    if avail_xch < 10:
        return min(base, 0.03)
    if avail_xch < 25:
        return min(base, 0.04)
    return base


def _smart_sniper_count_bounds(
    avail_xch: float, fills_per_day: float
) -> tuple[int, int]:
    """Return (cap, minimum) for sniper prep coins."""
    fills_per_day = _smart_float(fills_per_day)
    if fills_per_day > 10:
        activity_cap = 30
    elif fills_per_day > 3:
        activity_cap = 25
    else:
        activity_cap = 20

    avail_xch = max(0.0, _smart_float(avail_xch))
    if avail_xch < 3:
        return min(activity_cap, 6), 2
    if avail_xch < 10:
        return min(activity_cap, 12), 2
    if avail_xch < 25:
        return min(activity_cap, 18), 5
    return activity_cap, 5


def _round_smart_sniper_size_xch(value: float) -> float:
    """Round sniper offer sizes up to clean XCH increments."""
    import math

    value = max(0.0, _smart_float(value))
    if value <= 0:
        return 0.0

    if value < 0.05:
        step = 0.001
    elif value < 0.25:
        step = 0.005
    elif value < 1:
        step = 0.01
    else:
        step = 0.05

    return round(math.ceil((value - 1e-12) / step) * step, 6)


def _smart_sniper_size_xch(
    avail_xch: float,
    fills_per_day: float,
    daily_volume_xch: float = 0,
    orderbook: dict | None = None,
    arb_gap_bps: float = 0,
    fee_coin_size_xch: float = 0.001,
    min_size_xch: float = 0.01,
) -> float:
    """Derive each sniper probe size from wallet, activity, and visible depth."""
    avail_xch = max(0.0, _smart_float(avail_xch))
    if avail_xch <= 0:
        return 0.0

    orderbook = orderbook if isinstance(orderbook, dict) else {}
    fee_coin_size_xch = max(0.0, _smart_float(fee_coin_size_xch))
    min_size = max(
        _smart_float(min_size_xch, 0.01),
        fee_coin_size_xch * 2 if fee_coin_size_xch > 0 else 0,
    )

    pool_pct = _smart_sniper_pool_pct(avail_xch, fills_per_day)
    target_xch = avail_xch * pool_pct
    if target_xch <= 0:
        return _round_smart_sniper_size_xch(min_size)

    cap, _minimum = _smart_sniper_count_bounds(avail_xch, fills_per_day)
    target_count = max(1, cap)
    raw_size = target_xch / target_count

    # Avoid making one probe a meaningful share of a thin market's daily flow.
    daily_volume_xch = max(0.0, _smart_float(daily_volume_xch))
    if daily_volume_xch > 0:
        raw_size = min(raw_size, max(min_size, daily_volume_xch * 0.08))

    # Avoid posting a probe that is too large for the thinner side of the book.
    visible_depths = []
    for key in ("buy_depth_xch", "sell_depth_xch"):
        value = max(0.0, _smart_float(orderbook.get(key)))
        if value > 0:
            visible_depths.append(value)
    visible_depth = min(visible_depths) if visible_depths else 0.0
    if orderbook.get("has_data") and visible_depth > 0:
        raw_size = min(raw_size, max(min_size, visible_depth * 0.05))

    arb_gap_bps = max(0.0, _smart_float(arb_gap_bps))
    if arb_gap_bps >= 500:
        raw_size *= 1.5
    elif arb_gap_bps >= 200:
        raw_size *= 1.25
    elif arb_gap_bps <= 50:
        raw_size *= 0.85

    comp_spread = max(0.0, _smart_float(orderbook.get("competitor_spread_bps")))
    if comp_spread > 0:
        if comp_spread < 300:
            raw_size *= 1.15
        elif comp_spread > 1000:
            raw_size *= 0.85

    pool_cap = max(min_size, target_xch * 0.5)
    wallet_cap = max(min_size, avail_xch * 0.02)
    raw_size = min(raw_size, pool_cap, wallet_cap, 2.0)
    raw_size = max(raw_size, min_size)
    return _round_smart_sniper_size_xch(raw_size)


def _smart_sniper_prep_plan(
    avail_xch: float, fills_per_day: float, sniper_size_xch: float = 0.01
) -> dict:
    """Return wallet-scaled sniper pool sizing."""
    avail_xch = max(0.0, _smart_float(avail_xch))
    sniper_size_xch = max(0.0001, _smart_float(sniper_size_xch, 0.01))
    pct = _smart_sniper_pool_pct(avail_xch, fills_per_day)
    target_xch = avail_xch * pct

    cap, minimum = _smart_sniper_count_bounds(avail_xch, fills_per_day)
    count = _prep_count_from_budget(target_xch, sniper_size_xch, cap, minimum)
    return {
        "pct": pct,
        "target_xch": target_xch,
        "count": count,
        "pool_xch": round(sniper_size_xch * count, 4),
    }


_TOXICITY_PRESETS = {
    "gentle": {
        "toxicity_widen_start": 40,
        "toxicity_elevated_start": 65,
        "toxicity_throttle_start": 85,
        "toxicity_cancel_start": 95,
        "toxicity_throttle_secs": 60,
        "toxicity_decay_per_loop": 10,
        "toxicity_max_spread_multiplier": 1.5,
        "toxicity_min_throttle_signals": 2,
        "toxicity_cancel_enabled": False,
    },
    "balanced": {
        "toxicity_widen_start": 30,
        "toxicity_elevated_start": 55,
        "toxicity_throttle_start": 75,
        "toxicity_cancel_start": 90,
        "toxicity_throttle_secs": 120,
        "toxicity_decay_per_loop": 8,
        "toxicity_max_spread_multiplier": 2.0,
        "toxicity_min_throttle_signals": 2,
        "toxicity_cancel_enabled": False,
    },
    "defensive": {
        "toxicity_widen_start": 20,
        "toxicity_elevated_start": 45,
        "toxicity_throttle_start": 65,
        "toxicity_cancel_start": 85,
        "toxicity_throttle_secs": 180,
        "toxicity_decay_per_loop": 6,
        "toxicity_max_spread_multiplier": 2.0,
        "toxicity_min_throttle_signals": 1,
        "toxicity_cancel_enabled": False,
    },
}


def _smart_toxicity_defaults(
    avail_xch: float,
    avail_cat: float,
    liquidity_mode: str,
    risk_level: str,
    activity_level: str,
    fills_per_day: float,
    daily_volume: float,
    regime: str,
    arb_gap_bps: float,
    orderbook: dict,
) -> dict:
    """Recommend adverse-selection guard settings from wallet + market context."""
    avail_xch = max(0.0, _smart_float(avail_xch))
    avail_cat = max(0.0, _smart_float(avail_cat))
    fills_per_day = max(0.0, _smart_float(fills_per_day))
    daily_volume = max(0.0, _smart_float(daily_volume))
    arb_gap_bps = max(0.0, _smart_float(arb_gap_bps))
    liquidity_mode = str(liquidity_mode or "two_sided").lower().strip()
    risk_level = str(risk_level or "unknown").lower().strip()
    activity_level = str(activity_level or "unknown").lower().strip()
    regime = str(regime or "normal").lower().strip()
    orderbook = orderbook if isinstance(orderbook, dict) else {}

    risk_score = 0
    if avail_xch < 3:
        risk_score += 2
    elif avail_xch < 10:
        risk_score += 1
    elif avail_xch >= 25:
        risk_score -= 1

    if avail_cat <= 0 and liquidity_mode != "buy_only":
        risk_score += 1
    if liquidity_mode in ("buy_only", "sell_only"):
        risk_score += 1

    if risk_level == "risky":
        risk_score += 2
    elif risk_level == "thin":
        risk_score += 1
    elif risk_level == "healthy":
        risk_score -= 1

    if activity_level in ("dormant", "quiet"):
        risk_score += 1
    elif activity_level == "active":
        risk_score -= 1

    if regime == "extreme":
        risk_score += 2
    elif regime == "volatile":
        risk_score += 1
    elif regime == "quiet":
        risk_score -= 1

    if arb_gap_bps >= 500:
        risk_score += 2
    elif arb_gap_bps >= 200:
        risk_score += 1
    elif arb_gap_bps <= 50:
        risk_score -= 1

    if orderbook.get("api_ok", True):
        buy_offers = _nonnegative_int_or_none(orderbook.get("num_buy_offers")) or 0
        sell_offers = _nonnegative_int_or_none(orderbook.get("num_sell_offers")) or 0
        if orderbook.get("has_data") and min(buy_offers, sell_offers) <= 2:
            risk_score += 1
        elif buy_offers >= 15 and sell_offers >= 15:
            risk_score -= 1

    if fills_per_day >= 10 and daily_volume >= 5 and risk_score <= 0:
        risk_score -= 1

    if risk_score >= 3:
        level = "defensive"
    elif risk_score <= -3:
        level = "gentle"
    else:
        level = "balanced"

    preset = dict(_TOXICITY_PRESETS[level])
    preset["market_toxicity_enabled"] = True
    preset["toxicity_protection_level"] = level
    return preset


def _smart_position_floor(xch_total: float, trade_size_xch: float) -> float:
    """Small-wallet-aware minimum for MAX_POSITION_XCH."""
    xch_total = max(0.0, _smart_float(xch_total))
    trade_size_xch = max(0.0, _smart_float(trade_size_xch))
    if trade_size_xch > 0:
        wallet_cap = xch_total * 0.50 if xch_total > 0 else 5.0
        return round(max(0.1, min(5.0, trade_size_xch * 5, wallet_cap)), 1)

    if xch_total <= 0:
        return 5.0
    return round(max(0.1, min(5.0, xch_total * 0.10)), 1)


def _smart_initial_max_position(
    xch_total: float,
    trade_size_xch: float,
    risk_level: str,
    position_mult: float = 1.0,
) -> float:
    """Derive MAX_POSITION_XCH before the final ladder-consistency clamp."""
    xch_total = max(0.0, _smart_float(xch_total))
    if xch_total <= 0:
        return 5.0

    risk = str(risk_level or "moderate").lower().strip()
    if risk == "healthy":
        max_position = round(xch_total * 0.40, 1)
    elif risk == "moderate":
        max_position = round(xch_total * 0.30, 1)
    elif risk == "thin":
        max_position = round(xch_total * 0.20, 1)
    else:
        max_position = round(xch_total * 0.15, 1)

    floor = _smart_position_floor(xch_total, trade_size_xch)
    max_position = max(max_position, floor)
    if _smart_float(position_mult, 1.0) != 1.0:
        max_position = max(
            floor, round(max_position * _smart_float(position_mult, 1.0), 1)
        )
    return max_position


def _smart_trade_vwap(trades: dict) -> float:
    trade_list = (trades.get("trades") or []) if isinstance(trades, dict) else []
    sum_pv = sum(
        t.get("price", 0) * t.get("xch_amount", 0)
        for t in trade_list
        if t.get("price", 0) > 0 and t.get("xch_amount", 0) > 0
    )
    sum_v = sum(
        t.get("xch_amount", 0)
        for t in trade_list
        if t.get("price", 0) > 0 and t.get("xch_amount", 0) > 0
    )
    return (sum_pv / sum_v) if sum_v > 0 else 0


def _normalise_standalone_dexie_offer(
    offer: dict, *, expected_side: str, asset_id: str
) -> dict:
    """Return one exact Dexie offer row for the confidence provider."""

    if type(offer) is not dict:
        raise TypeError("Dexie offer must be an object")
    if expected_side not in {"buy", "sell"}:
        raise ValueError("Dexie offer side is invalid")
    target_asset = str(asset_id or "").strip().lower().removeprefix("0x")
    if len(target_asset) != 64 or any(
        character not in "0123456789abcdef" for character in target_asset
    ):
        raise ValueError("Dexie CAT asset identity is invalid")

    def rows(value):
        if type(value) is dict:
            return [value]
        if type(value) is list:
            return value
        raise TypeError("Dexie asset amounts must be objects or arrays")

    xch_amount = Decimal("0")
    cat_amount = Decimal("0")
    for item in rows(offer.get("offered", [])) + rows(offer.get("requested", [])):
        if type(item) is not dict:
            raise TypeError("Dexie asset amount must be an object")
        try:
            amount = Decimal(str(item.get("amount", "0")))
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError("Dexie asset amount is invalid") from exc
        if not amount.is_finite() or amount < 0:
            raise ValueError("Dexie asset amount is invalid")
        item_id = str(item.get("id", "")).strip().lower().removeprefix("0x")
        code = str(item.get("code", "")).strip().upper()
        if code == "XCH" or item_id in {"", "xch"}:
            xch_amount += amount
        elif item_id == target_asset:
            cat_amount += amount
    if xch_amount <= 0 or cat_amount <= 0:
        raise ValueError("Dexie offer does not contain positive XCH and CAT amounts")

    atomic_xch = xch_amount * Decimal("1000000000000")
    integral_xch = atomic_xch.to_integral_value()
    if atomic_xch != integral_xch:
        raise ValueError("Dexie XCH amount must resolve to whole mojos")
    offer_text = str(offer.get("offer") or "").strip()
    provider_offer_id = str(offer.get("id") or "").strip()
    trade_id = str(offer.get("trade_id") or "").strip().lower().removeprefix("0x")
    offer_identity = (
        hashlib.sha256(offer_text.encode("utf-8")).hexdigest()
        if offer_text
        else trade_id or provider_offer_id
    )
    if not offer_identity:
        raise ValueError("Dexie offer identity is missing")
    price = xch_amount / cat_amount
    price_text = format_decimal_plain(price)
    return {
        "offer_id": offer_identity,
        "provider_offer_id": provider_offer_id,
        "trade_id": trade_id,
        "price": price_text,
        "amount_mojos": int(integral_xch),
    }


def _resolve_smart_mid_price(
    ticker: dict,
    tibet: dict,
    spacescan: dict,
    trades: dict,
    orderbook: dict,
    market_confidence: object | None = None,
    messages: list | None = None,
) -> dict:
    """Resolve the best CAT-specific mid price Smart Settings can use.

    Require an executable two-sided Dexie order book. Ticker, explorer, and
    settled-trade values remain diagnostics only: none proves that both sides
    of the current public market can actually trade. ``tibet`` is accepted
    only for one-release call compatibility and is never consumed as evidence.
    """
    messages = messages if messages is not None else []
    del ticker
    dexie_price = Decimal("0")
    tibet_price = Decimal("0")
    spacescan_price = (
        spacescan.get("price_xch", 0)
        if isinstance(spacescan, dict) and spacescan.get("has_data")
        else 0
    )
    mid_price = Decimal("0")
    arb_gap_bps = Decimal("0")
    spacescan_gap_bps = Decimal("0")
    price_source = ""

    has_both_prices = False

    def confidence_field(name):
        if isinstance(market_confidence, dict):
            return market_confidence.get(name)
        return getattr(market_confidence, name, None)

    state = confidence_field("state")
    data_valid = confidence_field("data_valid")
    if data_valid is None:
        data_valid = state == "GREEN"
    trusted_midpoint = confidence_field("trusted_midpoint")
    trusted_bid = confidence_field("trusted_bid")
    trusted_ask = confidence_field("trusted_ask")
    if (
        data_valid is True
        and type(trusted_midpoint) is Decimal
        and type(trusted_bid) is Decimal
        and type(trusted_ask) is Decimal
        and trusted_bid > 0
        and trusted_bid <= trusted_midpoint <= trusted_ask
    ):
        mid_price = trusted_midpoint
        dexie_price = trusted_midpoint
        price_source = "trusted_offer_book"
        messages.append(f"Price: {mid_price:.8f} (trusted offer book)")
    else:
        messages.append(
            "Price unavailable: a valid attributable offer book is required"
        )

    try:
        exact_spacescan_price = Decimal(str(spacescan_price))
    except (InvalidOperation, TypeError, ValueError):
        exact_spacescan_price = Decimal("0")
    if exact_spacescan_price > 0 and mid_price > 0:
        spacescan_gap_bps = (
            abs(exact_spacescan_price - mid_price) / mid_price * Decimal("10000")
        )

    return {
        "dexie_price": dexie_price,
        "tibet_price": tibet_price,
        "mid_price": mid_price,
        "arb_gap_bps": arb_gap_bps,
        "spacescan_gap_bps": spacescan_gap_bps,
        "has_both_prices": has_both_prices,
        "price_source": price_source,
        "vwap_price": _smart_trade_vwap(trades),
    }


def _smart_dbx_defaults(asset_id: str) -> dict:
    """Pull DBX-related defaults from Dexie's live incentives feed.

    Returns the keys Smart Settings emits for the Market Intelligence
    section, populated from /v1/incentives when available, falling back
    to safe values when the API is unreachable. The tightest applicable
    spread cap is used so the bot stays inside both sides' qualifying
    range when only one side is set lower.
    """
    out: dict = {
        "dbx_max_spread_bps": 500,  # 5% — sane fallback if API is down
        "pair_incentivized": None,
        "dbx_buy_incentive": None,
        "dbx_sell_incentive": None,
    }
    if not asset_id:
        return out
    try:
        from dexie_incentives import fetch_incentives, get_pair_incentives

        bulk = fetch_incentives()
        if not bulk.get("success") and not bulk.get("incentives"):
            return out  # API unreachable — keep pair_incentivized=None
        pair = get_pair_incentives(asset_id)
        out["pair_incentivized"] = bool(pair.get("incentivized"))
        out["dbx_buy_incentive"] = pair.get("buy")
        out["dbx_sell_incentive"] = pair.get("sell")
        if pair.get("incentivized"):
            caps = [
                int(s.get("max_spread_bps") or 0)
                for s in (pair.get("buy"), pair.get("sell"))
                if s and (s.get("max_spread_bps") or 0) > 0
            ]
            if caps:
                out["dbx_max_spread_bps"] = min(caps)
    except Exception:
        pass
    return out


def _dbx_cap_outcome(
    *,
    pair_incentivized: bool | None,
    cap_bps: int,
    required_spread_bps: Decimal | int | float,
    requested: bool,
) -> dict:
    """Describe whether Dexie's reward cap is compatible with safe pricing.

    Incentive eligibility is never allowed to tighten the ladder below the
    spread required by the attributable offer-book policy.  The frontend uses
    this result to avoid offering a choice that the safety policy must undo.
    """
    cap = max(0, int(cap_bps or 0))
    required = max(Decimal("0"), Decimal(str(required_spread_bps or 0)))
    incentivized = pair_incentivized is True
    feasible = incentivized and cap > 0 and required <= Decimal(cap)
    reason = ""
    if incentivized and cap > 0 and not feasible:
        reason = (
            f"Safe offer-book policy requires a {required / Decimal('100'):.1f}% "
            f"spread, wider than Dexie's {Decimal(cap) / Decimal('100'):.1f}% "
            "reward cap."
        )
    return {
        "dbx_cap_feasible": feasible,
        "dbx_cap_requested": requested is True,
        "dbx_cap_applied": requested is True and feasible,
        "dbx_cap_blocked_reason": reason,
    }


def _fetch_dexie_orderbook_standalone(
    asset_id: str, *, own_offer_identities: frozenset[str] = frozenset()
) -> dict:
    """Fetch Dexie orderbook and calculate competitor spread/depth.

    Standalone version (no bot/market_intel needed) for Smart Defaults.

    F77 (2026-04-17): returned dict now distinguishes three cases
    previously conflated:
      - ``api_ok=True, has_data=True``  — API worked, competitors present
      - ``api_ok=True, has_data=False`` — API worked, no competitors
      - ``api_ok=False, error=...``     — API call failed; caller can warn
    Previously both of the latter two returned identical zeroed results,
    so the smart-defaults algorithm couldn't tell "we're alone on the
    book" from "Dexie returned a 500".
    """
    import requests as _req

    result = {
        "best_bid": Decimal("0"),
        "best_ask": Decimal("0"),
        "competitor_spread_bps": Decimal("0"),
        "buy_depth_xch": Decimal("0"),
        "sell_depth_xch": Decimal("0"),
        "num_buy_offers": 0,
        "num_sell_offers": 0,
        "has_data": False,
        "api_ok": False,
        "error": "",
        "provider_book": {"bids": [], "asks": []},
    }
    if not asset_id:
        result["error"] = "no asset_id"
        return result

    dexie_base = getattr(cfg, "DEXIE_API_BASE", "https://api.dexie.space")
    our_tag = str(getattr(cfg, "BOT_TAG", "") or "").strip()
    own_identities = frozenset(
        str(value or "").strip()
        for value in own_offer_identities
        if str(value or "").strip()
    )
    page_size = max(20, int(getattr(cfg, "DEXIE_ORDERBOOK_PAGE_SIZE", 200) or 200))

    try:
        # Sell side: CAT offered for XCH (ascending = cheapest first = best ask)
        # NOTE: Dexie API uses "offered_asset_id" / "requested_asset_id" params
        _record_api_call("dexie", "/v1/offers")
        sell_resp = _req.get(
            f"{dexie_base}/v1/offers",
            params={
                "offered": asset_id,
                "requested": "xch",
                "status": 0,
                "page_size": page_size,
                "sort": "price_asc",
            },
            timeout=8,
        )
        sell_ok = sell_resp.status_code == 200
        sell_offers = sell_resp.json().get("offers", []) if sell_ok else []

        # Buy side: XCH offered for CAT. Dexie sorts this direction as CAT per
        # XCH, so ascending returns the highest XCH-per-CAT bids first.
        _record_api_call("dexie", "/v1/offers")
        buy_resp = _req.get(
            f"{dexie_base}/v1/offers",
            params={
                "offered": "xch",
                "requested": asset_id,
                "status": 0,
                "page_size": page_size,
                "sort": "price_asc",
            },
            timeout=8,
        )
        buy_ok = buy_resp.status_code == 200
        buy_offers = buy_resp.json().get("offers", []) if buy_ok else []

        # F77: if EITHER leg of the orderbook failed, mark the call as
        # not-OK — we don't have a reliable snapshot of the competitor
        # book. Caller is expected to check `api_ok` before consuming
        # `best_bid` / `best_ask` / competitor metrics.
        if not sell_ok or not buy_ok:
            result["error"] = (
                f"sell HTTP {sell_resp.status_code}, buy HTTP {buy_resp.status_code}"
            )
            return result
        result["api_ok"] = True

        def is_ours(raw_offer, normalized):
            tags = raw_offer.get("tags", [])
            identities = {
                normalized["offer_id"],
                normalized["provider_offer_id"],
                normalized["trade_id"],
            }
            return bool(
                (isinstance(tags, list) and our_tag and our_tag in tags)
                or (identities - {""}) & own_identities
            )

        for side, raw_rows, provider_key in (
            ("sell", sell_offers, "asks"),
            ("buy", buy_offers, "bids"),
        ):
            for raw_offer in raw_rows:
                normalized = _normalise_standalone_dexie_offer(
                    raw_offer, expected_side=side, asset_id=asset_id
                )
                result["provider_book"][provider_key].append(
                    {
                        "offer_id": normalized["offer_id"],
                        "price": normalized["price"],
                        "amount_mojos": normalized["amount_mojos"],
                    }
                )
                if is_ours(raw_offer, normalized):
                    continue
                price = Decimal(normalized["price"])
                xch_amount = Decimal(normalized["amount_mojos"]) / Decimal(
                    "1000000000000"
                )
                if side == "sell":
                    if result["best_ask"] == 0 or price < result["best_ask"]:
                        result["best_ask"] = price
                    result["sell_depth_xch"] += xch_amount
                    result["num_sell_offers"] += 1
                else:
                    if price > result["best_bid"]:
                        result["best_bid"] = price
                    result["buy_depth_xch"] += xch_amount
                    result["num_buy_offers"] += 1

        # Sanity check: if bid > ask (inverted), the data is garbage — reset
        if result["best_bid"] > 0 and result["best_ask"] > 0:
            if result["best_bid"] >= result["best_ask"]:
                print(
                    f"[SMART_DEFAULTS] Orderbook inverted (bid {result['best_bid']:.10f} "
                    f">= ask {result['best_ask']:.10f}) — discarding"
                )
                result["best_bid"] = Decimal("0")
                result["best_ask"] = Decimal("0")

        # Calculate competitor spread
        if result["best_bid"] > 0 and result["best_ask"] > 0:
            mid = (result["best_bid"] + result["best_ask"]) / Decimal("2")
            if mid > 0:
                result["competitor_spread_bps"] = (
                    (result["best_ask"] - result["best_bid"]) / mid * Decimal("10000")
                )

        # has_data means "API succeeded AND competitors were found".
        # api_ok alone distinguishes "no competitors" from "API broken".
        result["has_data"] = result["api_ok"] and (
            result["num_buy_offers"] > 0 or result["num_sell_offers"] > 0
        )
        _state_tag = (
            "ok"
            if result["api_ok"]
            and (result["num_buy_offers"] or result["num_sell_offers"])
            else ("empty-book" if result["api_ok"] else "api-failed")
        )
        print(
            f"[SMART_DEFAULTS] Orderbook [{_state_tag}]: "
            f"bid={result['best_bid']:.8f}, ask={result['best_ask']:.8f}, "
            f"spread={api_server._bps_to_pct(result['competitor_spread_bps'])}, "
            f"buys={result['num_buy_offers']}, sells={result['num_sell_offers']}"
            + (f" — {result['error']}" if result["error"] else "")
        )
        return result
    except Exception as e:
        result["error"] = f"exception: {e}"
        print(f"[SMART_DEFAULTS] Orderbook fetch failed: {e}")
        return result


def _smart_market_own_offer_identities(asset_id: str) -> frozenset[str]:
    """Collect every durable and legacy identity owned by the active bot."""

    from database import get_active_offer_market_identities, get_open_offers

    identities = set(get_active_offer_market_identities(asset_id))
    for row in get_open_offers(cat_asset_id=asset_id):
        for key in (
            "trade_id",
            "dexie_id",
            "offer_hash",
            "publication_identity",
            "coin_id",
        ):
            value = str(row.get(key) or "").strip()
            if value:
                identities.add(value)
    return frozenset(identities)


def _smart_manual_reference_price() -> Decimal | None:
    """Operator's starting price, or None when it is not set."""

    try:
        price = Decimal(str(getattr(cfg, "MANUAL_REFERENCE_PRICE", "0") or "0"))
    except (ArithmeticError, TypeError, ValueError):
        return None
    return price if price.is_finite() and price > 0 else None


def _derive_smart_market_confidence(
    *,
    asset_id: str,
    risk_profile: str,
    provider_book: dict,
    own_offer_identities: frozenset[str],
    configured_offer_size_xch: Decimal,
    now: datetime,
):
    """Persist and derive Smart Settings from the normal runtime evidence path."""

    from market_runtime import OfferBookMarketRuntime

    size_mojos_decimal = configured_offer_size_xch * Decimal("1000000000000")
    size_mojos = int(size_mojos_decimal.to_integral_value())
    if size_mojos <= 0:
        raise ValueError("configured Smart Settings offer size is invalid")

    active_bot = getattr(api_server, "bot", None)

    def splash_health():
        if active_bot is None or not hasattr(active_bot, "_splash_confidence_health"):
            return {"running": False, "api_reachable": False, "peers": 0}
        return active_bot._splash_confidence_health()

    def splash_offers(requested_asset: str):
        if active_bot is None or not hasattr(
            active_bot, "_get_fresh_splash_confidence_offers"
        ):
            return []
        return active_bot._get_fresh_splash_confidence_offers(requested_asset, now=now)

    _thin_market = bool(getattr(cfg, "THIN_MARKET_MODE", False))
    runtime = OfferBookMarketRuntime(
        asset_id=asset_id,
        risk_preset=risk_profile,
        fetch_dexie_book=lambda requested_asset: (
            provider_book
            if requested_asset == asset_id
            else (_ for _ in ()).throw(ValueError("Smart Settings asset changed"))
        ),
        fetch_splash_offers=splash_offers,
        fetch_splash_health=splash_health,
        minimum_provider_count=1 if _thin_market else 2,
        thin_market=_thin_market,
        fallback_price=_smart_manual_reference_price() if _thin_market else None,
    )
    return runtime.refresh(
        own_offer_identities=own_offer_identities,
        configured_offer_size_mojos=size_mojos,
        now=now,
    ).confidence


def _smart_bootstrap_suggestion_reasons(
    market_confidence: object,
) -> tuple[str, ...]:
    """Return exact Follow-market conditions that justify Bootstrap guidance."""

    def field(name):
        if isinstance(market_confidence, dict):
            return market_confidence.get(name)
        return getattr(market_confidence, name, None)

    triggers = {
        "market_data_absent",
        "stale_provider_data",
        "one_sided_book",
        "insufficient_bid_depth",
        "insufficient_ask_depth",
    }
    raw_reasons = tuple(str(reason) for reason in (field("reason_codes") or ()))
    reasons = [str(reason) for reason in raw_reasons if str(reason) in triggers]
    bid = field("trusted_bid")
    ask = field("trusted_ask")
    if type(bid) is Decimal and type(ask) is Decimal and bid > 0 and ask >= bid:
        midpoint = (bid + ask) / Decimal("2")
        spread_bps = (ask - bid) / midpoint * Decimal("10000")
        if spread_bps > Decimal("1000"):
            reasons.append("wide_offer_book")
    if reasons and "single_provider_dependency" in raw_reasons:
        reasons.insert(0, "single_provider_dependency")
    return tuple(dict.fromkeys(reasons))


@bp.route("/api/smart-defaults")
def api_smart_defaults():
    """Calculate ALL smart default settings from live market data.

    Gathers wallet balances, prices from both exchanges, pool depth,
    competitor orderbook, and volatility history — then calculates
    every setting from real data. Works even when bot is stopped.

    ``liquidity_mode`` (query arg, default "two_sided") scopes the plan
    to one side of the book. In single-sided modes the disabled side's
    size / count / spare fields are returned as None / 0 so the save
    layer writes a clean config without stale SELL_* or BUY_* residue.
    """
    bot = api_server.bot
    try:
        xch_res = request.args.get("xch_reserve", 0)
        cat_res = request.args.get("cat_reserve", 0)
        risk_profile = request.args.get("risk_profile", "balanced")
        liquidity_mode = (
            (request.args.get("liquidity_mode", "two_sided") or "two_sided")
            .strip()
            .lower()
        )
        if liquidity_mode not in ("two_sided", "buy_only", "sell_only"):
            liquidity_mode = "two_sided"
        dbx_cap = (request.args.get("dbx_cap", "false") or "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        asset_id = (request.args.get("asset_id", "") or "").strip()
        cat_ticker_id = (request.args.get("cat_ticker_id", "") or "").strip()
        cat_name = (request.args.get("cat_name", "") or "").strip()
        cat_wallet_id = _positive_int_or_none(request.args.get("cat_wallet_id"))
        cat_decimals = _nonnegative_int_or_none(request.args.get("cat_decimals"))
        target_offers = _positive_int_or_none(request.args.get("target_offers"))
        keep_in_reserve_pct = request.args.get("keep_in_reserve_pct")
        position_limit_xch = request.args.get("position_limit_xch")
        return api_server._calculate_smart_defaults(
            xch_reserve=xch_res,
            cat_reserve=cat_res,
            risk_profile=risk_profile,
            liquidity_mode=liquidity_mode,
            dbx_cap=dbx_cap,
            asset_id=asset_id or None,
            cat_wallet_id=cat_wallet_id,
            cat_decimals=cat_decimals,
            cat_ticker_id=cat_ticker_id or None,
            cat_name=cat_name or None,
            target_offers=target_offers,
            keep_in_reserve_pct=keep_in_reserve_pct,
            position_limit_xch=position_limit_xch,
        )
    except Exception as e:
        import traceback

        tb = traceback.format_exc()
        print(f"[SMART_DEFAULTS] ERROR: {e}\n{tb}")
        log_event("error", "smart_defaults", f"Smart Settings failed: {e}")
        return jsonify(
            {"error": "Smart Settings calculation failed", "code": "SERVER_ERROR"}
        ), 500


_FILL_TIERS = ("inner", "mid", "outer", "extreme")
_BUY_PADDING_PCT = Decimal("2")
# Notes from the earlier sizing passes, quoting sizes the final pass replaces.
_REPLACED_SIZE_NOTES = (
    "Sell offer sizes scaled",
    "Topup buffer",
    "Tiers: inner",
    "CAT balance (",
    "Buy ladder sizes scaled",
    "Tier sizes scaled",
    "F62 asymmetric sizing",
    "F66 buy-side",
    "F64 sell sizing",
    "CAT topup budget capped",
    "F65 sell-side",
    "Sell sizes refitted",
    "Strategy:",
)
# Sell coins are sized from a price that can slip before Coin Prep runs.
_SELL_PRICE_ROOM_PCT = Decimal("5")


def _decimal_or_none(value) -> Decimal | None:
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _keep_in_reserve_pct(requested) -> Decimal:
    pct = _decimal_or_none(requested)
    if pct is None:
        pct = Decimal(str(getattr(cfg, "KEEP_IN_RESERVE_PCT", 12)))
    return max(Decimal("5"), min(Decimal("50"), pct))


def _chosen_position_limit(requested) -> Decimal | None:
    """The operator's own position limit, or None if they never set one.

    The page sends "auto" for a limit Smart Settings filled in itself.
    """
    if str(requested or "").strip().lower() == "auto":
        return None
    limit = _decimal_or_none(requested)
    if limit is None:
        limit = _decimal_or_none(getattr(cfg, "MAX_POSITION_XCH", None))
        if limit == _decimal_or_none(getattr(cfg, "MAX_POSITION_AUTO_XCH", None)):
            return None
    return limit if limit is not None and limit > 0 else None


def _position_limit_refusal(limit: Decimal | None, on_offer: Decimal, side: str):
    """The error for a ladder that breaks the limit and cannot be shrunk."""
    if limit is None or on_offer <= limit:
        return None
    return {
        "error": (
            f"Your position limit of {limit.normalize():f} XCH is too low for this "
            f"many {side} offers. Raise Max Position or ask for fewer offers, then "
            "run Smart Settings again."
        ),
        "code": "POSITION_LIMIT_TOO_LOW",
    }


def _put_balance_on_offer(
    result: dict,
    messages: list,
    *,
    asset_id: str,
    mid_price: Decimal,
    cat_decimals: int,
    available: dict,
    fees_xch: Decimal,
    reserve_pct: Decimal,
    limit_xch: Decimal | None,
    min_offer_xch: Decimal,
) -> dict | None:
    """Resize both ladders so only the reserve stays off the market.

    Keeps the counts, tier shape, spread and sell padding already chosen. A
    side too small to resize keeps the sizes it has, unless they break the
    operator's position limit: then the error to answer with is returned.
    """
    result["keep_in_reserve_pct"] = float(reserve_pct)
    result["coin_prep_buy_headroom_pct"] = float(_BUY_PADDING_PCT)
    result["position_limited"] = False
    average_sizes = []
    kept_old_sizes = False
    for side in ("buy", "sell"):
        result[f"expected_share_{side}_pct"] = None
        counts = {
            t: int(result.get(f"{side}_{t}_tier_count") or 0) for t in _FILL_TIERS
        }
        weights = {
            t: Decimal(str(result.get(f"{side}_{t}_size_xch") or 0))
            for t in _FILL_TIERS
        }
        plan = result.get("_capital_plan")
        if not int(result.get(f"max_active_{side}") or 0) or not any(counts.values()):
            if side == "buy" and isinstance(plan, dict):
                plan.update(
                    trading_xch=0.0,
                    trading_pct=0.0,
                    topup_buffer_xch=float(result.get("topup_pool_xch") or 0),
                )
            continue
        old_on_offer = sum(weights[t] * counts[t] for t in _FILL_TIERS)
        refusal = _position_limit_refusal(limit_xch, old_on_offer, side)
        costs = None
        padding = _BUY_PADDING_PCT
        fees = fees_xch
        if side == "sell":
            padding = Decimal(str(result["coin_prep_headroom_pct"]))
            # Every coin is rounded up to a whole smallest unit.
            fees = Decimal(sum(counts.values()) + 4).scaleb(-cat_decimals)
            costs = coin_sizing.sell_slot_costs(
                asset_id,
                mid_price,
                tier_counts=counts,
                spread_bps=Decimal(str(result["base_spread_bps"])),
                min_edge_bps=Decimal(str(result["min_edge_bps"])),
            )
            if costs is None:
                if refusal:
                    return refusal
                kept_old_sizes = True
                continue
        fill = fill_side(
            balance=available[side],
            fees=fees,
            reserve_pct=reserve_pct,
            padding_pct=padding,
            counts=counts,
            weights=weights,
            slot_costs=costs,
            limit_xch=limit_xch,
            min_offer_xch=min_offer_xch,
            price_room_pct=_SELL_PRICE_ROOM_PCT if side == "sell" else Decimal("0"),
        )
        if fill is None:
            if refusal:
                return refusal
            kept_old_sizes = True
            messages.append(
                f"The {side} side is too small to size around the reserve, so its "
                "offers keep the smallest workable plan."
            )
            continue
        for tier in _FILL_TIERS:
            size = float(fill.sizes[tier]) or None
            result[f"{side}_{tier}_size_xch"] = size
            result[f"{side}_{tier}_tier_spare_count"] = fill.spares[tier]
            if side == "sell":
                result[f"{tier}_size_xch"] = size
                result[f"{tier}_tier_spare_count"] = fill.spares[tier]
        step = Decimal("0.0001") if side == "buy" else Decimal(1).scaleb(-cat_decimals)
        topup = float(fill.topup.quantize(step, ROUND_DOWN))
        result["topup_pool_xch" if side == "buy" else "topup_pool_cat"] = topup
        share = float(round(fill.share_on_offer, 1))
        result[f"expected_share_{side}_pct"] = share
        on_offer = sum(fill.sizes[t] * counts[t] for t in _FILL_TIERS)
        average_sizes.append(on_offer / sum(counts.values()))
        if side == "buy" and isinstance(plan, dict):
            plan.update(
                trading_xch=float(round(on_offer, 4)),
                trading_pct=share,
                topup_buffer_xch=topup,
                topup_buffer_adequate=True,
            )
        if fill.limited_by == "position_limit":
            result["position_limited"] = True
    if average_sizes and not kept_old_sizes:
        messages[:] = [m for m in messages if not m.startswith(_REPLACED_SIZE_NOTES)]
    if average_sizes:
        result["default_trade_xch"] = float(
            min(average_sizes).quantize(Decimal("0.0001"), ROUND_DOWN)
        )
        result["max_trade_xch"] = max(
            float(result.get(f"{side}_{tier}_size_xch") or 0)
            for side in ("buy", "sell")
            for tier in _FILL_TIERS
        )
    return None


def _independent_depth_decision(
    offer_book_policy: dict,
    *,
    thin_market_mode: bool,
    market_confidence_state: str,
) -> tuple[dict | None, str | None]:
    """Refuse a shallow outside book, unless thin-market mode is on.

    Returns ``(refusal_payload, warning)``. Thin-market mode sizes a ladder
    for whatever market exists, so shallow independent depth is a warning
    there, never a refusal.
    """

    if offer_book_policy.get("independent_depth_sufficient"):
        return None, None
    if thin_market_mode:
        return None, (
            "Thin market: the outside Dexie book is shallower than this risk "
            "profile prefers, so the ladder is sized for the market that exists. "
            "Check the offer sizes before starting."
        )
    return (
        {
            "error": (
                "Smart Settings cannot safely size this ladder from the "
                "current independent offer-book depth"
            ),
            "code": "INSUFFICIENT_INDEPENDENT_DEPTH",
            "market_confidence": market_confidence_state,
            "offer_book_policy": offer_book_policy,
        },
        None,
    )


def _calculate_smart_defaults(
    xch_reserve=0.0,
    cat_reserve=0.0,
    risk_profile="balanced",
    liquidity_mode="two_sided",
    dbx_cap=False,
    asset_id=None,
    cat_wallet_id=None,
    cat_decimals=None,
    cat_ticker_id=None,
    cat_name=None,
    target_offers=None,
    keep_in_reserve_pct=None,
    position_limit_xch=None,
):
    """Smart Defaults v2 — data-driven settings from 30 days of market data.

    Replaces v1's snapshot-only approach with deep analysis:
    - 30 days of Dexie trade history (fill rate, volume, trends)
    - 30d/90d ticker ranges (real volatility, not just 24h)
    - Dexie executable-book depth and settled-trade evidence
    - Spacescan token health (holders, activity, supply)
    - Bot's own performance history (if available)

    Falls back gracefully to v1-style calculations if any source fails.
    """
    # ── RISK PROFILE ──────────────────────────────────────────────────────────
    # Multipliers applied to Smart Settings outputs. Balanced = no change.
    #
    # F77 (2026-04-17): capital/sizing multipliers no longer pinned at 1.0 for
    # all three profiles. Conservative now deploys LESS capital into the
    # trading ladder (keeping a larger cushion), and uses FEWER slots (so
    # each slot is thicker and less spread out). Balanced/Aggressive keep
    # current behaviour as the reference (full capital, full slot count).
    #
    # Profiles affect:
    #  - Capital deployed (conservative shrinks the trading-XCH budget)
    #  - Number of offers (conservative runs a shorter ladder)
    #  - Spread width (conservative earns more per fill)
    #  - Requote speed (conservative lets offers ride longer)
    #  - Position-cap sensitivity (conservative trips sooner)
    #  - Inventory rebalancing (conservative rebalances gentler)
    #  - Safety buffers (conservative keeps more spares)
    _RISK_PROFILES = {
        "conservative": {
            # ── Capital / sizing ──
            # F77: actually deploy less capital — "conservative" was cosmetic
            # before (same capital as balanced, only spread differed). 0.85
            # means 85% of the trading-XCH budget is committed; the other
            # 15% stays as extra buffer on top of the backend's normal
            # headroom. 0.80 offer count means fewer slots (7 vs 10 at
            # default), each slot thicker and less spread out.
            "capital_mult": 0.85,
            "max_offers_mult": 0.80,
            "inner_tier_mult": 1.0,
            "tier_size_mult": 1.0,
            # ── Spread behaviour ──
            "spread_bps_mult": 1.10,  # wider base spread (earn more per fill)
            "spread_step_mult": 1.20,  # wider requote threshold (let offers ride)
            # ── Risk / inventory ──
            "position_mult": 0.75,  # tighter position CB (trip sooner)
            "skew_mult": 0.75,  # gentler inventory rebalancing
            # ── Safety buffers ──
            "spare_adj": +1,  # +1 spare per active tier
            "coin_prep_adj": +0.5,  # more coin-prep buffer (floor enforced at 2.0 max)
        },
        "balanced": {
            # Baseline — everything at 1.0 (full wallet into trading ladder)
            "capital_mult": 1.0,
            "max_offers_mult": 1.0,
            "inner_tier_mult": 1.0,
            "tier_size_mult": 1.0,
            "spread_bps_mult": 1.0,
            "spread_step_mult": 1.0,
            "position_mult": 1.0,
            "skew_mult": 1.0,
            "spare_adj": 0,
            "coin_prep_adj": 0.0,
        },
        "aggressive": {
            # ── Capital / sizing (same as balanced — already at max) ──
            # capital can't exceed 100% and adding slots beyond the balanced
            # budget just makes each slot thinner → worse fill economics.
            # "Aggressive" differentiates through tighter spreads, faster
            # requote, looser inventory limits, not more capital.
            "capital_mult": 1.0,
            "max_offers_mult": 1.0,
            "inner_tier_mult": 1.0,
            "tier_size_mult": 1.0,
            # ── Spread behaviour ──
            "spread_bps_mult": 0.92,  # tighter base spread (more competitive)
            "spread_step_mult": 0.85,  # tighter requote threshold (chase price)
            # ── Risk / inventory ──
            "position_mult": 1.25,  # looser position CB (allow larger swings)
            "skew_mult": 1.25,  # harder inventory rebalancing
            # ── Safety buffers ──
            "spare_adj": 0,  # baseline spares
            "coin_prep_adj": 0.0,  # baseline coin-prep buffer
        },
    }
    _rp = _RISK_PROFILES.get(
        str(risk_profile).lower().strip(), _RISK_PROFILES["balanced"]
    )
    active_buy_only = liquidity_mode == "buy_only"
    active_sell_only = liquidity_mode == "sell_only"
    _risk_profile_name = str(risk_profile).lower().strip()
    if _risk_profile_name not in _RISK_PROFILES:
        _risk_profile_name = "balanced"
    print(f"[SMART_DEFAULTS v2] Risk profile: {_risk_profile_name}")
    # ─────────────────────────────────────────────────────────────────────────

    from decimal import Decimal
    from market_data_collector import collect_all_market_data, analyze_market_data

    active_cat = getattr(api_server, "_active_cat", {}) or {}
    asset_id = (
        (str(asset_id).strip() if asset_id else "")
        or active_cat.get("asset_id")
        or (cfg.CAT_ASSET_ID if hasattr(cfg, "CAT_ASSET_ID") else "")
    )
    decimals = (
        cat_decimals
        if cat_decimals is not None
        else active_cat.get("decimals") or getattr(cfg, "CAT_DECIMALS", 3)
    )
    ticker_id = (
        (str(cat_ticker_id).strip() if cat_ticker_id else "")
        or active_cat.get("ticker_id")
        or (cfg.CAT_TICKER_ID if hasattr(cfg, "CAT_TICKER_ID") else "")
    )
    cat_wid = (
        cat_wallet_id or active_cat.get("wallet_id") or getattr(cfg, "CAT_WALLET_ID", 2)
    )
    cat_name = (
        (str(cat_name).strip() if cat_name else "")
        or active_cat.get("name")
        or getattr(cfg, "CAT_NAME", "CAT")
    )
    if ticker_id and "_" not in ticker_id:
        ticker_id = f"{ticker_id}_XCH"

    if not asset_id:
        return jsonify({"error": "No trading pair selected"})
    normalized_asset_id = str(asset_id).strip().lower().removeprefix("0x")
    if len(normalized_asset_id) != 64 or any(
        character not in "0123456789abcdef" for character in normalized_asset_id
    ):
        return jsonify({"error": "Selected CAT asset identity is invalid"}), 400
    asset_id = normalized_asset_id

    trade_size = api_server._safe_float(request.args.get("trade_size", 0))
    messages = []

    # Validate the current executable Follow market before reading wallet
    # balances or mutating any Smart Settings cache. An invalid market can
    # only suggest the separately accepted Bootstrap workflow.
    own_offer_identities = _smart_market_own_offer_identities(asset_id)
    orderbook = _fetch_dexie_orderbook_standalone(
        asset_id, own_offer_identities=own_offer_identities
    )
    configured_size_candidates = [
        Decimal(str(trade_size or 0)),
        Decimal(str(getattr(cfg, "XCH_COIN_SIZE", 0) or 0)),
    ]
    for side in ("BUY", "SELL"):
        for tier in ("INNER", "MID", "OUTER", "EXTREME"):
            configured_size_candidates.append(
                Decimal(str(getattr(cfg, f"{side}_{tier}_SIZE_XCH", 0) or 0))
            )
    configured_market_size = max(
        (value for value in configured_size_candidates if value > 0),
        default=Decimal("0.005"),
    )
    market_confidence = _derive_smart_market_confidence(
        asset_id=asset_id,
        risk_profile=_risk_profile_name,
        provider_book=orderbook.get("provider_book", {"bids": [], "asks": []}),
        own_offer_identities=own_offer_identities,
        configured_offer_size_xch=configured_market_size,
        now=datetime.now(timezone.utc),
    )
    data_valid = getattr(
        market_confidence,
        "data_valid",
        market_confidence.state == "GREEN",
    )
    bootstrap_reason_codes = _smart_bootstrap_suggestion_reasons(market_confidence)
    bootstrap_suggested = bool(bootstrap_reason_codes)
    thin_market_mode = bool(getattr(cfg, "THIN_MARKET_MODE", False))
    if thin_market_mode and data_valid is True:
        # Thin-market mode sizes a ladder for whatever market exists: a wide,
        # shallow or one-sided book is a warning here, never a refusal.
        bootstrap_suggested = False
    if data_valid is not True or bootstrap_suggested:
        reason_codes = list(market_confidence.reason_codes)
        if bootstrap_suggested:
            message = (
                "Follow market is unsuitable; Bootstrap may be configured separately"
            )
        elif thin_market_mode:
            message = (
                "No price is available for this token: Dexie shows no two-sided "
                "book. Set a starting price, then run Smart Settings again"
            )
        else:
            message = "Follow market data is invalid"
        log_event(
            "warning",
            "smart_defaults_market_confidence_blocked",
            message,
        )
        return (
            jsonify(
                {
                    "error": message,
                    "code": (
                        "BOOTSTRAP_SUGGESTED"
                        if bootstrap_suggested
                        else "MARKET_DATA_INVALID"
                    ),
                    "market_confidence": market_confidence.state,
                    "market_data_valid": data_valid is True,
                    "provider_redundancy": getattr(
                        market_confidence, "provider_redundancy", 0
                    ),
                    "follow_capacity_fraction": str(
                        getattr(
                            market_confidence,
                            "follow_capacity_fraction",
                            Decimal("0"),
                        )
                    ),
                    "market_stage": getattr(
                        market_confidence, "market_stage", "INVALID"
                    ),
                    "reason_codes": reason_codes,
                    "bootstrap_suggested": bootstrap_suggested,
                    "bootstrap_reason_codes": list(bootstrap_reason_codes),
                }
            ),
            409,
        )

    print("\n[SMART_DEFAULTS v2] === Gathering 30 days of market data ===")
    log_event(
        "info",
        "smart_defaults",
        f"Smart Settings: gathering 30 days of market data for {cat_name}",
    )

    # ---- 1. Wallet balances (same as v1 — always needed) ----
    # F62 (2026-04-09): use UNCONFIRMED (projected post-pending) balance.
    #
    # History:
    #  • V1 used `spendable_balance` which excluded coins locked in active
    #    offers. Running Smart Settings while trading sized the ladder for
    #    half the wallet.
    #  • F62 first moved to `confirmed_wallet_balance` (full post-pending
    #    balance) so the ladder sizes against the whole wallet.
    #  • But confirmed_wallet_balance DROPS temporarily when a self-tx is
    #    pending (e.g. during a coin-prep combine). If the user reruns
    #    Smart Settings while a combine is in-flight, confirmed has spent
    #    the old coins but the new output isn't confirmed yet → a 15-20%
    #    temporary dip → Smart Settings computes smaller tier sizes →
    #    persisted to .env → next coin prep run creates a crippled ladder.
    #
    # Using `unconfirmed_wallet_balance` (confirmed + pending_change) is
    # stable during self-transactions: the combine tx pays 80 XCH back to
    # the wallet as pending change, so unconfirmed stays ~81 XCH throughout
    # even when confirmed drops to 66. That's the right number for sizing.
    #
    # The variable name stays `xch_spendable` / `cat_spendable` to avoid
    # a sprawling rename, but it now holds the projected post-pending total.
    xch_spendable = 0
    cat_spendable = 0
    has_wallet = False
    _pending_tx_count = 0
    try:
        from wallet import get_wallet_balance, WALLET_ID_XCH

        xr = get_wallet_balance(WALLET_ID_XCH)
        if xr and xr.get("success"):
            wb = xr.get("wallet_balance") or {}
            # Prefer unconfirmed (confirmed + pending); fall back to
            # confirmed, then spendable, for wallet backends that don't
            # report all three fields.
            _raw_total = api_server._safe_float(wb.get("unconfirmed_wallet_balance", 0))
            if _raw_total <= 0:
                _raw_total = api_server._safe_float(
                    wb.get("confirmed_wallet_balance", 0)
                )
            if _raw_total <= 0:
                _raw_total = api_server._safe_float(wb.get("spendable_balance", 0))
            xch_spendable = _raw_total / 1e12
            # F62 (2026-04-09): track pending tx count so we can WARN
            # the user (or the GUI) if Smart Settings is running during
            # in-flight wallet operations. Both confirmed and unconfirmed
            # are subject to transient inconsistency mid-tx.
            _pending_tx_count += int(wb.get("pending_coin_removal_count", 0) or 0)
            has_wallet = True
        cr = get_wallet_balance(cat_wid)
        if cr and cr.get("success"):
            wb = cr.get("wallet_balance") or {}
            _raw_total = api_server._safe_float(wb.get("unconfirmed_wallet_balance", 0))
            if _raw_total <= 0:
                _raw_total = api_server._safe_float(
                    wb.get("confirmed_wallet_balance", 0)
                )
            if _raw_total <= 0:
                _raw_total = api_server._safe_float(wb.get("spendable_balance", 0))
            cat_spendable = _raw_total / (10**decimals)
            _pending_tx_count += int(wb.get("pending_coin_removal_count", 0) or 0)
        wallet_balances = api_server.cache_balance_snapshot(
            asset_id=asset_id,
            cat_wallet_id=cat_wid,
            balances={
                "xch": {"total": xch_spendable, "spendable": xch_spendable},
                "cat": {"total": cat_spendable, "spendable": cat_spendable},
            },
            source="smart_defaults",
        )
        xch_spendable = wallet_balances["xch"]["total"]
        cat_spendable = wallet_balances["cat"]["total"]
        has_wallet = has_wallet or xch_spendable > 0 or cat_spendable > 0
        if has_wallet:
            messages.append(f"Wallet: {xch_spendable:.2f} XCH (total)")
            print(
                f"[SMART_DEFAULTS v2] Wallet (total): {xch_spendable:.4f} XCH, {cat_spendable:.0f} CAT"
            )
            # F62 (2026-04-09): warn loudly if there are in-flight wallet
            # transactions. Even using `unconfirmed_wallet_balance`, the
            # balance can still be briefly inconsistent between submission
            # and inclusion. Running Smart Settings during a pending
            # combine/split is the classic cause of "inflated" tier sizes
            # that then fail at coin prep time.
            if _pending_tx_count > 0:
                warn_msg = (
                    f"WARNING: {_pending_tx_count} pending wallet tx(s) in flight. "
                    f"Smart Settings results may be off — wait ~30s for the wallet "
                    f"to settle and re-run, or coin prep may fail."
                )
                messages.append(warn_msg)
                print(f"[SMART_DEFAULTS v2] {warn_msg}")
                log_event(
                    "info",
                    "smart_defaults_pending_tx",
                    f"Smart Settings ran during {_pending_tx_count} pending tx(s); "
                    f"recommend waiting for wallet to settle.",
                )
    except Exception as e:
        print(f"[SMART_DEFAULTS v2] Wallet fetch failed: {e}")
        messages.append("Wallet: not available")

    # ---- 2. V2: Collect all market data (keep slow-changing Spacescan cache) ----
    try:
        from database import clear_market_analysis_cache

        clear_market_analysis_cache(asset_id, keep_analysis_types=("spacescan",))
        print(
            "[SMART_DEFAULTS v2] Cleared market analysis cache for fresh data (kept Spacescan cache)"
        )
    except Exception:
        pass  # clear_market_analysis_cache may not exist yet — that's fine
    raw = collect_all_market_data(asset_id, ticker_id, decimals)
    analysis = analyze_market_data(raw, asset_id)

    # Extract key data for calculations
    ticker = raw.get("dexie_ticker") or {}
    trades = raw.get("dexie_trades") or {}
    tibet = {"has_data": False, "status": "retired"}
    spacescan = raw.get("spacescan") or {}
    db_hist = raw.get("internal_db") or {}

    vol = analysis.get("volatility", {})
    liq = analysis.get("liquidity", {})
    health = analysis.get("token_health", {})
    bot_perf = analysis.get("bot_performance", {})
    quality = analysis.get("data_quality", {})
    risk_level = health.get("risk_level", "moderate")

    orderbook["best_bid"] = market_confidence.trusted_bid or Decimal("0")
    orderbook["best_ask"] = market_confidence.trusted_ask or Decimal("0")
    orderbook["buy_depth_xch"] = Decimal(
        market_confidence.independent_bid_depth_mojos
    ) / Decimal("1000000000000")
    orderbook["sell_depth_xch"] = Decimal(
        market_confidence.independent_ask_depth_mojos
    ) / Decimal("1000000000000")
    if orderbook["has_data"]:
        messages.append(
            f"Competitors: {orderbook['num_buy_offers']}B/{orderbook['num_sell_offers']}S"
        )

    # ---- 3. Prices (from collected data + orderbook/trade fallbacks) ----
    price_info = _resolve_smart_mid_price(
        ticker,
        tibet,
        spacescan,
        trades,
        orderbook,
        market_confidence=market_confidence,
        messages=messages,
    )
    trusted_mid_price = price_info["mid_price"]
    if type(trusted_mid_price) is not Decimal:
        return jsonify({"error": "Trusted market midpoint is not exact"}), 409
    mid_price_decimal = trusted_mid_price
    dexie_price = float(price_info["dexie_price"])
    mid_price = float(mid_price_decimal)
    arb_gap_bps = float(price_info["arb_gap_bps"])
    spacescan_gap_bps = float(price_info["spacescan_gap_bps"])
    has_both_prices = price_info["has_both_prices"]
    price_source = price_info["price_source"]
    vwap_price = price_info["vwap_price"]
    if not mid_price:
        return jsonify({"error": "No executable Dexie price available"})

    # ══════════════════════════════════════════════════════════════
    # V2 CALCULATION PHASE — data-driven from 30 days of history
    # ══════════════════════════════════════════════════════════════

    print(
        f"[SMART_DEFAULTS v2] === Calculating settings (data quality: {quality.get('quality', '?')}) ==="
    )

    # ═══ V2: BASE SPREAD (from fill rate + volume) ═══
    # The plan's logic: fill rate determines base, then adjust
    fills_per_day = liq.get("fills_per_day", 0)
    daily_volume = liq.get("daily_volume_xch", 0)

    # Fallback: if no individual trade records but ticker has 30d volume,
    # estimate fill rate from aggregated ticker data
    ticker_volume_30d = ticker.get("volume_30d", 0)
    if fills_per_day == 0 and daily_volume == 0 and ticker_volume_30d > 0:
        daily_volume = ticker_volume_30d / 30.0
        # Estimate fills/day from volume and typical trade size
        avg_trade_est = trade_size if trade_size > 0 else 0.1
        fills_per_day = daily_volume / avg_trade_est if avg_trade_est > 0 else 0
        print(
            f"[SMART_DEFAULTS v2] Using ticker 30d volume fallback: "
            f"{ticker_volume_30d:.2f} XCH total → {daily_volume:.2f}/day, ~{fills_per_day:.1f} fills/day"
        )

    if fills_per_day > 10 and daily_volume > 5:
        # Active market — tight spreads work
        spread_base = 300  # 3%
        messages.append(
            f"Active market: {fills_per_day:.0f} fills/day, {daily_volume:.1f} XCH/day → tighter spread"
        )
    elif fills_per_day > 3 and daily_volume > 1:
        # Moderate market
        spread_base = 500  # 5%
        messages.append(
            f"Moderate market: ~{fills_per_day:.1f} fills/day, {daily_volume:.1f} XCH/day → balanced spread"
        )
    elif fills_per_day > 0.5 or daily_volume > 0.1:
        # Quiet market — profit per trade matters more
        spread_base = 700  # 7%
        messages.append(
            f"Quiet market: ~{fills_per_day:.1f} fills/day, {daily_volume:.2f} XCH/day → wider spread"
        )
    elif ticker_volume_30d > 0:
        # Very low volume but ticker shows SOME activity
        spread_base = 700  # 7%
        messages.append(
            f"Low volume: {ticker_volume_30d:.2f} XCH in 30 days → wider spread"
        )
    else:
        # Genuinely no trade data anywhere
        spread_base = 500
        messages.append("No trade data available — using moderate spread")

    # V2: Volatility adjustment (from 30-day analysis, not just 24h)
    regime = vol.get("regime", "normal")
    quiet_phase = vol.get("quiet_phase", False)
    range_90d_pct = vol.get("range_90d_pct", 0)

    # ─── VWAP from trade history ───
    # Weighted average price by XCH volume — better price anchor than simple average.
    vwap_price = 0
    trade_list = (trades.get("trades") or []) if isinstance(trades, dict) else []
    if len(trade_list) >= 3:
        _sum_pv = sum(
            t.get("price", 0) * t.get("xch_amount", 0)
            for t in trade_list
            if t.get("price", 0) > 0 and t.get("xch_amount", 0) > 0
        )
        _sum_v = sum(
            t.get("xch_amount", 0)
            for t in trade_list
            if t.get("price", 0) > 0 and t.get("xch_amount", 0) > 0
        )
        if _sum_v > 0:
            vwap_price = _sum_pv / _sum_v
            print(
                f"[SMART_DEFAULTS v2] VWAP (30d): {vwap_price:.8f} XCH "
                f"(vs live Dexie {dexie_price:.8f})"
            )
            messages.append(f"VWAP (30d): {vwap_price:.8f}")
    # Settled-trade VWAP is diagnostic context only. It cannot replace or
    # blend the exact trusted offer-book midpoint used for Smart Settings.

    if regime == "extreme":
        vol_adj = 200  # +2%
    elif regime == "volatile":
        vol_adj = 100  # +1%
    elif regime == "quiet":
        vol_adj = -50  # −0.5%
    else:
        vol_adj = 0  # normal — no adjustment

    # Retired AMM compatibility values. No spread decision consumes them.
    pool_adj = 0
    pool_xch = 0
    real_slippage_bps = 0

    # V2: Competition adjustment
    comp_adj = 0
    comp_spread = orderbook.get("competitor_spread_bps", 0)
    if comp_spread > 0:
        if comp_spread < spread_base * 0.8:
            comp_adj = -50  # Competitors tighter — narrow a bit
        elif comp_spread > spread_base * 1.5:
            comp_adj = 50  # Competitors wider — widen a bit

    # V2: Spacescan token-health adjustment (context, not live pricing)
    health_adj = 0
    activity_level = health.get("activity_level", "unknown")
    if risk_level == "risky":
        health_adj += 100
    elif risk_level == "thin":
        health_adj += 50

    if activity_level == "dormant":
        health_adj += 75
    elif activity_level == "quiet":
        health_adj += 50
    elif activity_level == "active" and risk_level == "healthy":
        health_adj -= 25

    # V2: Explorer price sanity check
    sanity_adj = 0
    if spacescan_gap_bps > 2500:
        sanity_adj = 75
        messages.append(
            f"Spacescan price differs from executable markets by {api_server._bps_to_pct(spacescan_gap_bps)} — staying conservative"
        )
    elif spacescan_gap_bps > 1000:
        sanity_adj = 25
        messages.append(
            f"Spacescan price is {api_server._bps_to_pct(spacescan_gap_bps)} away from live venues — sanity buffer added"
        )

    # One-release compatibility value; cross-provider AMM arbitrage is retired.
    arb_buffer = 0

    # V2: Quiet-phase buffer — token is in a temporary lull; widen spread to
    # survive the (likely inevitable) return to normal volatility.
    quiet_phase_adj = 0
    if quiet_phase:
        quiet_phase_adj = 150  # +1.5% — absorbs the snap-back move
        messages.append(
            f"Quiet phase detected (90d range {range_90d_pct:.1f}% >> 30d) "
            f"— spread widened for snap-back protection"
        )

    # One-release compatibility value; AMM pool trends are retired.
    pool_trend_adj = 0

    # ═══ FINAL BASE SPREAD ═══
    base_spread_bps = (
        spread_base
        + vol_adj
        + pool_adj
        + comp_adj
        + health_adj
        + sanity_adj
        + arb_buffer
        + quiet_phase_adj
        + pool_trend_adj
    )
    base_spread_bps = max(250, min(1000, base_spread_bps))  # 2.5% floor, 10% ceiling

    # ── RISK PROFILE: base spread ──────────────────────────────────────────────
    # Conservative widens the spread (earn more per fill, fill less often).
    # Aggressive tightens it (more competitive, more fills, smaller margin).
    # Applied before inner_edge / requote so all derived values stay consistent.
    if _rp["spread_bps_mult"] != 1.0:
        base_spread_bps = max(
            250, min(1000, round(base_spread_bps * _rp["spread_bps_mult"]))
        )

    print(
        f"[SMART_DEFAULTS v2] Spread: {spread_base} base + {vol_adj} vol({regime}) + "
        f"{pool_adj} pool + {comp_adj} comp + {health_adj} health + "
        f"{sanity_adj} sanity + {arb_buffer} arb + {quiet_phase_adj} quiet + "
        f"{pool_trend_adj} pool_trend = {api_server._bps_to_pct(base_spread_bps)}"
        + (
            f" [×{_rp['spread_bps_mult']} {_risk_profile_name}]"
            if _rp["spread_bps_mult"] != 1.0
            else ""
        )
    )

    # ═══ INNER EDGE ═══
    inner_edge_bps = max(100, int(base_spread_bps * 0.4))

    # ═══ MIN/MAX SPREAD ═══
    # Keep Smart Defaults internally consistent with the runtime ladder rule:
    # the outer spread must stay at least 1.5x wider than the inner edge.
    required_outer_bps = (inner_edge_bps * 3 + 1) // 2  # ceil(inner_edge_bps * 1.5)
    min_spread_bps = max(200, int(base_spread_bps * 0.6), required_outer_bps)
    max_spread_bps = max(min_spread_bps * 2, min(int(base_spread_bps * 2), 1500))

    # ═══ VOLATILITY WINDOW ═══
    # V2: Set based on actual data depth and volatility regime
    if regime == "extreme" or regime == "volatile":
        volatility_window = 4  # Short window — respond fast to volatile markets
    elif db_hist.get("price_count", 0) > 100:
        volatility_window = 24  # Deep history — look at a full day
    elif db_hist.get("price_count", 0) > 20:
        volatility_window = 8
    else:
        volatility_window = 4  # New bot — keep it responsive

    # ═══ REQUOTE ═══
    # Offer-book noise allowance: use the observed competitor spread when a
    # two-sided book exists, otherwise retain a conservative fixed baseline.
    # Keep the complete derivation exact because live order-book spreads are
    # Decimals and mixing them with float multipliers crashes on Windows.
    requote_bps = _derive_requote_bps(
        base_spread_bps=base_spread_bps,
        competitor_spread_bps=comp_spread,
        regime=regime,
        spread_step_mult=_rp["spread_step_mult"],
    )
    typical_impact_bps = (
        Decimal(str(comp_spread)) / Decimal("2") if comp_spread > 0 else Decimal("500")
    )

    print(
        f"[SMART_DEFAULTS v2] Requote: {api_server._bps_to_pct(requote_bps)} "
        f"(book noise={api_server._bps_to_pct(typical_impact_bps)})"
    )

    # ═══ RESERVES ═══
    # Smart Defaults does NOT touch reserves — that's the user's choice.
    # We still calculate available amounts using the user's current reserve setting.

    # ═══ V2: MAX POSITION (from token health) ═══
    # Max position = how much inventory imbalance is tolerated before the
    # circuit breaker disables one side.  Must be large enough that normal
    # fill clustering doesn't constantly trip the breaker.
    # Floor: at least 5× trade size so a small run of fills doesn't halt.
    risk_level = health.get("risk_level", "moderate")
    if has_wallet and xch_spendable > 0:
        if risk_level == "healthy":
            max_position = round(xch_spendable * 0.40, 1)  # 40% for healthy tokens
        elif risk_level == "moderate":
            max_position = round(xch_spendable * 0.30, 1)  # 30% for moderate
        elif risk_level == "thin":
            max_position = round(xch_spendable * 0.20, 1)  # 20% for thin
        else:
            max_position = round(xch_spendable * 0.15, 1)  # 15% for risky
        # Floor: at least 5× trade size so fills don't trip breaker too fast
        min_position = round(trade_size * 5, 1) if trade_size > 0 else 5.0
        max_position = max(max_position, min_position)
    else:
        max_position = 5.0

    # ── RISK PROFILE: max position ─────────────────────────────────────────────
    # Conservative trips circuit breaker sooner (less inventory risk exposure).
    # Aggressive allows bigger inventory swings before halting one side.
    # Floor kept at min_position so a single fill doesn't immediately trip it.
    if _rp["position_mult"] != 1.0:
        _min_pos = round(trade_size * 5, 1) if trade_size > 0 else 5.0
        max_position = max(_min_pos, round(max_position * _rp["position_mult"], 1))

    max_position = _smart_initial_max_position(
        xch_spendable if has_wallet else 0,
        trade_size,
        risk_level,
        _rp["position_mult"],
    )

    # ═══ V2: SKEW INTENSITY (from price trend) ═══
    price_trend = trades.get("price_trend_pct", 0) if trades else 0
    if abs(price_trend) > 10:
        skew_intensity = 0.5  # Trending → aggressive rebalancing
    elif liq.get("level") == "very_low":
        skew_intensity = 0.2  # Low volume → gentle
    else:
        skew_intensity = 0.3  # Moderate default

    # ── RISK PROFILE: skew intensity ───────────────────────────────────────────
    # Conservative: gentler skew — let inventory drift rather than forcing rebalance.
    # Aggressive: snap back to neutral faster to stay balanced.
    # Clamped 0.1–0.8 so we never fully disable or max-out the skew.
    if _rp["skew_mult"] != 1.0:
        skew_intensity = max(0.1, min(0.8, round(skew_intensity * _rp["skew_mult"], 2)))

    # ═══ EMERGENCY BRAKE ═══
    # V2: Use 30-day max single-day move for better calibration
    max_move = vol.get("max_single_move_pct", 0)
    if max_move > 0:
        max_mid_move = max(2.0, min(20.0, max_move * 2))  # 2x worst day
    elif vol.get("range_30d_pct", 0) > 0:
        max_mid_move = max(2.0, min(20.0, vol["range_30d_pct"] / 3))
    else:
        max_mid_move = 5.0

    # ═══ DYNAMIC BAND (DYNAMIC_LIMIT_PCT) ═══
    # How wide the ±% band around the EMA reference should be.
    # Must comfortably contain the token's real swing range — a band that's
    # too tight causes false rejects on legitimate volatile moves.
    # For quiet-phase tokens, use the 90d range (their true volatility profile)
    # instead of the misleadingly calm 30d window.
    range_30d_pct = vol.get("range_30d_pct", 0)
    band_basis = (
        range_90d_pct
        if (quiet_phase and range_90d_pct > range_30d_pct)
        else range_30d_pct
    )
    if regime == "extreme":
        dynamic_limit_pct = max(
            100, round(band_basis * 1.5 / 5) * 5
        )  # ≥100%, rounded to 5
    elif regime == "volatile":
        dynamic_limit_pct = max(60, round(band_basis * 1.5 / 5) * 5)  # ≥60%
    elif regime == "quiet":
        dynamic_limit_pct = max(20, round(band_basis * 1.5 / 5) * 5)  # ≥20%
    else:
        dynamic_limit_pct = max(40, round(band_basis * 1.5 / 5) * 5)  # ≥40% normal
    # AMM pool-depth correction is retired; book depth and churn are handled by
    # the visible offer-book confidence thresholds below.
    _pool_band_bump = 0

    dynamic_limit_pct = min(dynamic_limit_pct, 200)  # Hard ceiling 200%
    if dynamic_limit_pct == 0:
        dynamic_limit_pct = 50  # Fallback if no data
    _band_note = (
        " (using 90d range — quiet phase)"
        if (quiet_phase and range_90d_pct > range_30d_pct)
        else ""
    )
    if _pool_band_bump:
        _band_note += f" (+{_pool_band_bump}% thin-pool shock buffer)"
    messages.append(
        f"Dynamic band: ±{dynamic_limit_pct}% ({regime} regime){_band_note}"
    )

    # ═══ STEP-CHANGE GUARD (MAX_STEP_CHANGE_FRACTION) ═══
    # Rejects a price fetch that moved more than N% from the previous reading.
    # Purpose: catch API glitches, not legitimate market moves.
    # Set to 2× the worst observed single day — generous enough that real
    # volatility doesn't falsely trip it, tight enough to catch bad data.
    # Disabled (0) for extreme tokens where any move is plausible.
    if regime == "extreme":
        max_step_change_pct = 0  # Disable — too risky to reject real moves
        messages.append("Step-change guard: disabled (extreme volatility)")
    elif max_move > 0:
        raw_step = max_move * 2.0  # 2× worst single-day move observed
        max_step_change_pct = max(15, min(40, round(raw_step / 5) * 5))
        messages.append(
            f"Step-change guard: {max_step_change_pct}% (2× {max_move:.0f}% worst day)"
        )
    elif range_30d_pct > 0:
        max_step_change_pct = max(15, min(40, round(range_30d_pct / 5) * 5))
        messages.append(f"Step-change guard: {max_step_change_pct}% (from 30d range)")
    else:
        max_step_change_pct = 0  # No data — leave disabled

    # Legacy arb threshold remains readable for one release but no longer
    # authorizes a decision. Material movement is governed by book confidence.
    if regime == "extreme":
        arb_alert_threshold_bps = 500
    elif regime == "volatile":
        arb_alert_threshold_bps = 350
    elif regime == "quiet":
        arb_alert_threshold_bps = 100
    else:
        arb_alert_threshold_bps = 200
    arb_alert_threshold_bps = min(arb_alert_threshold_bps, 1000)
    tibet_shock_cancel_trigger_pct = 0

    # ═══ LOOP SECONDS (volatility + fill-rate aware) ═══
    # Primary driver: volatility regime (price shock response speed).
    # Secondary: fill rate — high-fill markets need fast fill detection
    # regardless of volatility, because spare coins deplete quickly.
    if regime == "extreme":
        loop_seconds = 30
    elif regime == "volatile":
        loop_seconds = 45
    elif regime == "quiet":
        loop_seconds = 90
    else:
        loop_seconds = 60
    # Fill-rate override: can only tighten the loop, never loosen it.
    # A busy market burning through spare coins faster than the loop detects
    # fills will eventually run dry mid-ladder.
    if fills_per_day > 10 and loop_seconds > 30:
        loop_seconds = 30  # Very active: match extreme-volatility speed
    elif fills_per_day > 5 and loop_seconds > 45:
        loop_seconds = 45  # Active: match volatile speed

    # ═══ REQUOTE BATCH SIZE ═══
    # How many offers to cancel/recreate per requote pass.
    # Volatile tokens need smaller batches — individual offers matter more
    # and wallet contention is higher when things move fast.
    if regime in ("extreme", "volatile"):
        requote_batch_size = 3
    else:
        requote_batch_size = 5

    # ═══ PRICE RAILS ═══
    # V2: Use 30-day range with buffer instead of arbitrary ±50%
    high_30d = ticker.get("high_30d", 0)
    low_30d = ticker.get("low_30d", 0)
    if high_30d > 0 and low_30d > 0:
        range_30d = high_30d - low_30d
        min_mid = max(0, low_30d - range_30d * 0.5)  # 50% below 30d low
        max_mid = high_30d + range_30d * 0.5  # 50% above 30d high
        messages.append(f"Price rails from 30d range: {low_30d:.8f} – {high_30d:.8f}")
    else:
        min_mid = mid_price * 0.5 if mid_price > 0 else 0
        max_mid = mid_price * 1.5 if mid_price > 0 else 0

    # Safety floor: rails must straddle the price the bot actually trades
    # against, which is what the Save validator checks (bot_state.pricing.mid).
    # The executable Dexie book is the only live price authority.
    live_price = dexie_price
    if live_price > 0:
        min_max_mid = live_price * 1.15
        if max_mid < min_max_mid:
            messages.append(
                f"Price rail ceiling raised to 15% above live price "
                f"({live_price:.8f} → {min_max_mid:.8f}) — market is above 30d high"
            )
            max_mid = min_max_mid
        if min_mid > live_price * 0.85:
            min_mid = live_price * 0.85

    # ═══ COMPETITOR AWARENESS ═══
    competitor_enabled = True

    # ═══ COIN PREP HEADROOM ═══
    # Extra size added to each prepared coin so the bot has room for price drift
    # between when a coin is prepped and when it's used. Volatile tokens need
    # wider headroom — their price can move more between prep and use.
    if regime == "extreme":
        coin_prep_headroom_pct = 15
    elif regime == "volatile":
        coin_prep_headroom_pct = 12
    elif regime == "quiet":
        coin_prep_headroom_pct = 7
    else:
        coin_prep_headroom_pct = 10

    # ═══ TIER SPARE COUNTS (F62) ═══
    # How many backup prepared coins to keep per tier.
    # Fill rate drives the absolute counts; position-inner always gets the
    # biggest buffer because inner offers sit closest to mid and fill first.
    #
    # Under reverse-buy (the default), these counts flow to:
    #   _sell_spare_inner  = _spare_inner   → CAT inner size (position inner on sell side)
    #   _buy_spare_extreme = _spare_inner   → XCH extreme size (position inner on buy side)
    # So bumping `_spare_inner` adds spares to the most-active tier on BOTH sides.
    #
    # Ratios are monotonic inner > mid > outer > extreme, matching the fill
    # frequency gradient. Absolute values are ~2× the pre-F62 defaults so a
    # fresh-deploy ladder doesn't immediately trip the coin-health alarm.
    if fills_per_day > 10:
        _spare_inner = 15  # Very active: fills arrive faster than coin prep
        _spare_mid = 8
        _spare_outer = 4
        _spare_extreme = 2
    elif fills_per_day > 3:
        _spare_inner = 10  # Active: large cluster buffer, heavy inner bias
        _spare_mid = 5
        _spare_outer = 3
        _spare_extreme = 2
    elif fills_per_day > 0.5:
        _spare_inner = 7  # Moderate: meaningful buffer, inner-weighted
        _spare_mid = 4
        _spare_outer = 2
        _spare_extreme = 1
    else:
        # Quiet / no-data: still keep a solid inner buffer so back-to-back
        # fills never leave the most-active tier empty while coin prep runs.
        _spare_inner = 5
        _spare_mid = 3
        _spare_outer = 1
        _spare_extreme = 1

    # ── RISK PROFILE: spare coin adjustment ────────────────────────────────────
    # Conservative adds +1 spare to each active tier (more TX safety buffer
    # so a sudden fill cluster doesn't leave the ladder exposed while coin prep runs).
    # Aggressive keeps standard counts (more capital deployed in offers instead).
    if _rp["spare_adj"] != 0:
        _spare_inner = max(0, _spare_inner + _rp["spare_adj"])
        if _spare_mid > 0:
            _spare_mid = max(0, _spare_mid + _rp["spare_adj"])
        if _spare_outer > 0:
            _spare_outer = max(0, _spare_outer + _rp["spare_adj"])
        if _spare_extreme > 0:
            _spare_extreme = max(0, _spare_extreme + _rp["spare_adj"])

    # ═══ F63 (2026-04-10): PRICE SHOCK SPARE FLOOR ═══
    # During a full-ladder requote (price move), the bot needs enough spare
    # coins to create the first wave of replacements BEFORE any old offers
    # are cancelled. Floor: 50% of each tier's live count.
    import math as _math_spare

    # Note: _target_n is set later after capital plan. These spares are
    # computed from the market-activity _market_n estimate which drives
    # tier count decisions. The actual tier counts (_smart_n_*) are set
    # after the capital plan, so we apply the floor AGAIN after they're
    # finalized — see the second F63 block below the capital plan.
    # For now, just mark that the shock floor should be applied.
    _apply_shock_floor = True

    # ═══ COIN PREP MULTIPLIER ═══
    # Calculated later, after the capital plan — needs _smart_trade_size and _smart_max_buy.
    coin_prep_multiplier = 1.0  # Placeholder; overwritten below after capital plan.

    # ═══ V2 Data Quality Messages ═══
    quality_score = quality.get("score", 0)
    quality_label = quality.get("quality", "unknown")
    # F77 (2026-04-17): fold the orderbook API status into the quality
    # label. The orderbook is fetched in this function (not inside
    # market_data_collector), so _assess_data_quality doesn't see it —
    # we splice its status in here. If the API failed, add it to the
    # existing "(partial: ...)" caveat; otherwise leave the label alone.
    if not orderbook.get("api_ok", True):
        if "(partial:" in quality_label:
            # Merge with existing caveat
            quality_label = quality_label.replace(
                "(partial:", "(partial: dexie_orderbook,"
            )
        else:
            quality_label = f"{quality_label} (partial: dexie_orderbook)"
    messages.append(f"Data quality: {quality_score}% ({quality_label})")

    # Volatility info
    if vol.get("confidence") == "high":
        messages.append(
            f"Volatility: {vol['regime']} ({vol.get('std_dev_pct', 0):.1f}% daily std dev)"
        )
    elif vol.get("range_30d_pct", 0) > 0:
        messages.append(
            f"30d range: {vol['range_30d_pct']:.1f}% ({vol.get('regime', 'normal')})"
        )

    # Trade/volume info — show individual trades OR ticker volume
    if trades and trades.get("total_count", 0) > 0:
        messages.append(
            f"30d trades: {trades['total_count']} ({trades.get('volume_trend', '?')} volume)"
        )
    elif ticker_volume_30d > 0:
        messages.append(f"30d volume: {ticker_volume_30d:.2f} XCH (from ticker)")

    # Token health
    if health.get("holder_count", 0) > 0:
        messages.append(
            f"Token: {health['holder_count']} holders, {risk_level} risk, {activity_level} activity"
        )

    # Bot's own history
    if bot_perf.get("has_history"):
        messages.append(f"Bot history: {db_hist.get('fill_count', 0)} fills")
    else:
        messages.append("Bot: first run — will improve with trading history")

    # ═══ Fee estimation (Coinset) ═══
    # Use Coinset to estimate realistic fee coin sizes rather than hard-coded defaults.
    # Fee coin size must comfortably exceed the fee so change can recycle.
    #
    # F82 (2026-04-20): target-seconds is now risk-profile driven (was
    # hardcoded 120s). Conservative waits longer (cheaper fees, tolerates
    # slower confirms), aggressive pays for speed (higher fees, rapid
    # refresh). Also fetch a one-tier-faster quote to catch congestion
    # spikes — ``tx_fees`` takes the max of the two so the fee coin size
    # covers a sudden mempool surge.
    if _risk_profile_name == "conservative":
        _fee_target_secs = 300
    elif _risk_profile_name == "aggressive":
        _fee_target_secs = 60
    else:
        _fee_target_secs = 120
    _fee_spike_secs = max(30, int(_fee_target_secs / 2))
    try:
        from tx_fees import get_suggested_transaction_fee

        # Typical CAT spend ~35M cost units.
        _fee_est = get_suggested_transaction_fee(
            target_seconds=_fee_target_secs, cost=35_000_000
        )
        _fee_est_60 = get_suggested_transaction_fee(
            target_seconds=_fee_spike_secs, cost=35_000_000
        )
        if _fee_est.get("available"):
            _fee_mojos = int(_fee_est.get("fee_mojos", 0) or 0)
            _fee_mojos_60 = int(_fee_est_60.get("fee_mojos", 0) or 0)
            # Use the higher of 60s/120s for headroom — covers congestion spikes
            _peak_fee_mojos = max(_fee_mojos, _fee_mojos_60)
            _peak_fee_xch = _peak_fee_mojos / 1e12
            # Fee coin must be at least 20x the peak fee so it can recycle ~10 times
            # before a top-up is needed. Hard minimum 0.001 XCH.
            _fee_coin_raw = max(0.001, _peak_fee_xch * 20)
            # Round up to 3 significant figures for cleanliness
            import math as _math

            if _fee_coin_raw >= 0.001:
                _magnitude = 10 ** (_math.floor(_math.log10(_fee_coin_raw)) - 2)
                _fee_coin_size = round(
                    _math.ceil(_fee_coin_raw / _magnitude) * _magnitude, 6
                )
            else:
                _fee_coin_size = 0.001
            _smart_fee_xch = (
                round(_peak_fee_xch, 10)
                if _peak_fee_xch > 0
                else float(getattr(cfg, "TRANSACTION_FEE_XCH", Decimal("0.000001")))
            )
            messages.append(
                f"Fee (Coinset, {_fee_target_secs}s target / {_fee_spike_secs}s peak, "
                f"{_risk_profile_name}): {_peak_fee_xch:.8f} XCH "
                f"→ coin size {_fee_coin_size:.4f} XCH"
            )
        else:
            # Coinset unavailable — preserve existing values
            _fee_coin_size = float(getattr(cfg, "FEE_COIN_SIZE_XCH", Decimal("0.001")))
            _smart_fee_xch = float(
                getattr(cfg, "TRANSACTION_FEE_XCH", Decimal("0.000001"))
            )
    except Exception:
        _fee_coin_size = float(getattr(cfg, "FEE_COIN_SIZE_XCH", Decimal("0.001")))
        _smart_fee_xch = float(getattr(cfg, "TRANSACTION_FEE_XCH", Decimal("0.000001")))

    # ═══ Capital Allocation — reserve-first, scales from 1 XCH to thousands ═══
    # Reserve-first: everything sized from what the user is willing to risk.
    # xch_reserve / cat_reserve arrive as ABSOLUTE amounts from the frontend
    # (XCH and tokens respectively — the reserve input fields hold absolute values,
    # not percentages).  Cap at spendable so a large reserve never goes negative.
    _xch_reserve = min(xch_spendable, max(0.0, float(xch_reserve or 0)))
    _cat_reserve = min(cat_spendable, max(0.0, float(cat_reserve or 0)))
    _avail_xch = max(0.0, xch_spendable - _xch_reserve)
    _avail_cat = max(0.0, cat_spendable - _cat_reserve)

    # Practical minimum: Dexie offers below this aren't worth a taker's fee
    _MIN_OFFER_XCH = 0.005

    # ── Percentage-based pool allocation ──
    # Fee pool: 3% of available → buy fee coins at Coinset-estimated size.
    # The former AMM sniper pool is retired; bounded opportunity orders reuse
    # ordinary prepared tier coins and are governed by trusted book depth.
    _FEE_PCT = 0.03
    _SNIPER_PCT = 0.0
    _smart_sniper_size = 0.0

    _fee_pool_target = _avail_xch * _FEE_PCT
    _fee_prep_count = _smart_fee_prep_count(_avail_xch, _fee_coin_size, _FEE_PCT)
    _fee_pool_xch = _fee_coin_size * _fee_prep_count

    _smart_sniper_prep = 0
    _sniper_pool_xch = 0.0

    # ── Active-side capital allocation ───────────────────────────────────────
    # Every buy needs XCH and every sell needs CAT. Two-sided mode uses the
    # smaller budget; a single-sided mode sizes from its active asset only.
    # XCH fee coins remain a separate allocation in every mode.
    #
    # Tim's mental model:
    #   1. Subtract the user's reserve (do not touch).
    #   2. Bottleneck = min(post-pools XCH, avail CAT × mid_price).
    #   3. Carve 10% off the bottleneck for the topup buffer (large unbroken
    #      coins the topup worker splits when a tier runs short).
    #   4. Remaining 90% = trading budget per side (symmetric).
    #
    # NOTE: do NOT pre-shrink the CAT side by a "prep overhead" factor here.
    # The capital-plan solver below (_solve_base_cat) already accounts for
    # headroom + spare overhead when it sizes the ladder, and the CAT
    # feasibility clamp at the end scales tier sizes down if coin prep
    # overshoots. Applying overhead HERE just flips the bottleneck the wrong
    # way (e.g. treating 113 XCH-worth of CAT as 71) and leaves huge amounts
    # of capital stranded in the topup buffer.
    _post_pools_xch = max(0.0, _avail_xch - _fee_pool_xch - _sniper_pool_xch)
    if mid_price and mid_price > 0 and _avail_cat > 0:
        _cat_xch_equiv = float(
            round(_xch_value_for_cat_exact(_avail_cat, mid_price_decimal), 4)
        )
    else:
        _cat_xch_equiv = None
    if active_buy_only:
        _bottleneck_xch = _post_pools_xch
        _cat_limited_trading = False
    elif active_sell_only:
        _bottleneck_xch = _cat_xch_equiv or 0.0
        _cat_limited_trading = False
    elif _cat_xch_equiv is not None:
        _bottleneck_xch = min(_post_pools_xch, _cat_xch_equiv)
        _cat_limited_trading = _cat_xch_equiv < _post_pools_xch
    else:
        _bottleneck_xch = _post_pools_xch
        _cat_limited_trading = False
    # Kept for downstream message formatting — same value as bottleneck when
    # CAT is binding, else matches the raw XCH equivalent.
    _cat_xch_capacity = _cat_xch_equiv

    # F62 (2026-04-09): topup buffer percentage computed fresh from market
    # activity, NOT read from cfg. Smart Settings is supposed to recompute
    # every field from scratch — the topup pool should behave like every
    # other slider on the page. Reading `cfg.TOPUP_POOL_PCT` was letting
    # a stale 0.10 from an earlier Smart Settings run silently override
    # the new recommendation.
    #
    # Scale with fill rate: busier markets burn spare coins faster, so a
    # bigger reserve buys more autonomous runtime between refreshes.
    # Quiet markets can run leaner and put more capital into the trading
    # ladder. The band is 15–25% so the trading capacity always sits
    # comfortably above 75% of avail.
    if fills_per_day > 10:
        _TOPUP_BUFFER_PCT = 0.25  # Very active: 25% — fast cluster burn
    elif fills_per_day > 3:
        _TOPUP_BUFFER_PCT = 0.20  # Active: 20% — ~2 days of autonomous runtime
    elif fills_per_day > 0.5:
        _TOPUP_BUFFER_PCT = 0.15  # Moderate: 15% — standard buffer
    else:
        _TOPUP_BUFFER_PCT = 0.15  # Quiet: 15% — minimum healthy buffer
    _topup_buffer_cat = (
        round(_avail_cat * _TOPUP_BUFFER_PCT, 3) if _avail_cat > 0 else 0
    )
    _topup_buffer_reserve = round(_bottleneck_xch * _TOPUP_BUFFER_PCT, 4)
    if _topup_buffer_reserve > _bottleneck_xch:
        _topup_buffer_reserve = round(_bottleneck_xch, 4)

    # F55 (2026-04-09): Initialise the FINAL topup buffer value upfront so
    # the API response always has a real number even when the capital plan
    # branch below didn't run (insufficient capital). It's recomputed inside
    # the main capital plan as offers are sized, then bumped by the 2× largest
    # tier guard.
    _topup_buffer_xch = _topup_buffer_reserve

    # Remaining 90% becomes the trading budget — same value on both sides
    # so the ladder is perfectly symmetric and coin prep fits on both sides.
    _trading_xch = max(0.0, round(_bottleneck_xch - _topup_buffer_reserve, 4))

    # F62 (2026-04-09): save independent per-side budgets so the asymmetric
    # sizing block at the end of the capital plan can solve each side from
    # its own pool. The main plan still runs with the symmetric `_trading_xch`
    # (which uses the smaller of the two budgets) for backward compat with
    # the existing clamps — those output a SELL-side-safe base_size. F62
    # then overrides the BUY side with its own max, independently.
    _orig_xch_budget = max(0.0, round(_post_pools_xch - _topup_buffer_reserve, 4))
    if _cat_xch_equiv is not None and _cat_xch_equiv > 0:
        _cat_topup_reserve_xch_equiv = round(_cat_xch_equiv * _TOPUP_BUFFER_PCT, 4)
        _orig_cat_budget_xch = max(
            0.0, round(_cat_xch_equiv - _cat_topup_reserve_xch_equiv, 4)
        )
    else:
        _cat_topup_reserve_xch_equiv = 0.0
        _orig_cat_budget_xch = 0.0

    # ── Market activity drives offer count ──
    # Capital determines SIZES; market activity determines how many offers to maintain.
    # 3× wider distribution: the same total XCH per tier is spread across 3× more
    # price slots, so each individual offer is ~1/3 the size but populates more
    # of the book. Total XCH deployed per tier is unchanged.
    if fills_per_day > 10:
        _market_n = 60
    elif fills_per_day > 3:
        _market_n = 45
    elif fills_per_day > 0.5:
        _market_n = 36
    else:
        _market_n = 24

    # The operator's own offers-per-side choice wins over the activity-based
    # count; sizes are then solved so that many offers fit the balance.
    if target_offers is not None and 1 <= int(target_offers) <= 200:
        _market_n = int(target_offers)

    # Hard cap: never more offers than the minimum floor can support
    # (uses 2.5 as an approximate capital factor before tier selection)
    _max_possible_n = max(2, int(_trading_xch / (_MIN_OFFER_XCH * 2.5)))
    _target_n = min(_market_n, _max_possible_n)

    # AMM pool-impact caps are retired; the market-confidence layer scales
    # independent order-book depth to configured offer size.
    _pool_note = ""

    # ── RISK PROFILE: capital deployment ──────────────────────────────────────
    # Scales the trading XCH pool, not the offer count.  This keeps the same
    # number of offers (market-activity-driven) but makes each offer
    # proportionally smaller/larger.  Scaling _target_n would produce the
    # opposite of what's wanted: fewer offers ÷ same XCH = BIGGER per-offer
    # size, which is wrong for a conservative profile.
    if _rp["capital_mult"] != 1.0:
        _trading_xch = max(0.0, round(_trading_xch * _rp["capital_mult"], 4))

    # NOTE: CAT-limited bottleneck handling now lives in the bottleneck-driven
    # capital allocation block above (uses _PREP_OVERHEAD to account for
    # headroom + spare coin overhead). Do NOT re-clamp _trading_xch here — that
    # would override the overhead-adjusted capacity with the raw CAT XCH
    # equivalent and re-introduce the over-allocation bug.

    # Trading pct computed here so it reflects the definitive value (post-CAT-limit).
    _trading_pct = round(_trading_xch / _avail_xch * 100, 1) if _avail_xch > 0 else 0.0

    # ── Market regime → tier size multipliers ──
    # Sizes are relative to base_size (mid tier = 1×).
    # Inner is the offer closest to mid — fills most often.  It should be
    # modestly larger than mid (to capture more spread per fill) but NOT
    # so large that each fill locks up disproportionate capital.
    # Outer/extreme are sized up relative to previous values because in
    # volatile markets those tiers do fill, and larger outer offers catch
    # bigger moves efficiently.  Capital is redistributed from inner → outer.
    if regime in ("volatile", "extreme"):
        _size_mults = (1.2, 1.0, 0.75, 0.40)
        _tier_style = "spread"  # price reaches outer tiers regularly
    elif fills_per_day > 10:
        _size_mults = (1.5, 1.0, 0.65, 0.30)
        _tier_style = "balanced"  # active market, all tiers fill occasionally
    elif fills_per_day > 1:
        _size_mults = (1.8, 1.0, 0.55, 0.25)
        _tier_style = "standard"  # moderate, inner still largest
    else:
        _size_mults = (2.5, 1.0, 0.40, 0.15)
        _tier_style = "concentrated"  # quiet, put capital where fills happen

    # ── Market regime → count distribution ──
    # What fraction of total offers goes to each tier.
    if regime in ("volatile", "extreme"):
        _count_dist = (0.30, 0.30, 0.25, 0.15)
    elif fills_per_day > 10:
        _count_dist = (0.35, 0.30, 0.22, 0.13)
    elif fills_per_day > 1:
        _count_dist = (0.42, 0.30, 0.20, 0.08)
    else:
        _count_dist = (0.52, 0.33, 0.12, 0.03)

    # ── Auto-disable tiers whose offer size would be below the practical floor ──
    # Estimate base size using current 4-tier factor, then check each tier.
    _TIER_AVG_EST = sum(d * m for d, m in zip(_count_dist, _size_mults))
    _base_est = _trading_xch / max(1, _target_n * _TIER_AVG_EST * 2.0)
    _max_tiers = 4
    if _base_est * _size_mults[3] < _MIN_OFFER_XCH:
        _max_tiers = 3
    if _max_tiers >= 3 and _base_est * _size_mults[2] < _MIN_OFFER_XCH:
        _max_tiers = 2

    # Zero out disabled tiers
    _size_mults = (
        _size_mults[0],
        _size_mults[1],
        _size_mults[2] if _max_tiers >= 3 else 0.0,
        _size_mults[3] if _max_tiers == 4 else 0.0,
    )
    # Redistribute count weight from disabled tiers into inner
    _cd = list(_count_dist)
    if _max_tiers < 4:
        _cd[0] += _cd[3]
        _cd[3] = 0.0
    if _max_tiers < 3:
        _cd[0] += _cd[2]
        _cd[2] = 0.0
    _total_cd = sum(_cd) or 1.0
    _count_dist = tuple(c / _total_cd for c in _cd)

    # Final capital factor with confirmed tiers.
    # NOTE (2026-04-07): removed legacy × 2.0 multiplier.  The × 2 assumed the
    # trading budget was shared between buy and sell sides, but buy offers lock
    # XCH and sell offers lock CAT — each side drains its own wallet, so the
    # full _trading_xch belongs to the buy side (and full _avail_cat to sell).
    # Previously ~50% of the XCH budget went unused on the XCH side.
    _TIER_AVG = sum(d * m for d, m in zip(_count_dist, _size_mults))
    _TIER_CAPITAL_FACTOR = round(_TIER_AVG, 4)

    # Reverse-buy effective factor.  When BUY_LADDER_REVERSED is on the GUI
    # swaps the buy-side count distribution (inner↔extreme, mid↔outer) so the
    # densest counts move to the smallest-size positions.  Effective buy
    # weighting therefore uses count_dist applied in reverse against size_mults.
    # In normal mode this collapses to the same value as _TIER_AVG.
    # F82 (2026-04-20): Smart Settings always recommends reverse-buy ON (see
    # ``"buy_ladder_reversed": True`` in the response ~line 9611, set by F78).
    # Force the internal computation to match so the returned sizes are
    # position-indexed under reverse=True and consistent with the returned
    # flag. Previously this read cfg.BUY_LADDER_REVERSED, so when cfg was
    # already True the sizes were computed reversed but the frontend did an
    # extra swap on top, flipping them to the wrong orientation. Sell-only
    # mode has no buy ladder so the flag is forced False there at line ~9798.
    _buy_ladder_reversed = liquidity_mode != "sell_only"
    _BUY_TIER_AVG = (
        sum(_count_dist[3 - i] * _size_mults[i] for i in range(4))
        if _buy_ladder_reversed
        else _TIER_AVG
    )
    _BUY_TIER_FACTOR = round(_BUY_TIER_AVG, 4)

    # Spare overhead (in base_size units): prepared spare coins live outside
    # active offers but still consume capital.  Include them in the divisor so
    # base_size × (active + spares + headroom) ≈ side budget exactly.
    # Sell-side spares stay in size order; buy-side spares are display-swapped
    # under reverse buy so the heaviest spare lands on the smallest size.
    _SPARE_OVERHEAD = (
        _spare_inner * _size_mults[0]
        + _spare_mid * _size_mults[1]
        + _spare_outer * _size_mults[2]
        + _spare_extreme * _size_mults[3]
    )
    _BUY_SPARE_OVERHEAD = (
        sum(
            (_spare_inner, _spare_mid, _spare_outer, _spare_extreme)[3 - i]
            * _size_mults[i]
            for i in range(4)
        )
        if _buy_ladder_reversed
        else _SPARE_OVERHEAD
    )
    _CP_HEADROOM_MULT = 1.0 + (coin_prep_headroom_pct / 100.0)

    # ── Defaults ──
    _smart_max_buy = int(getattr(cfg, "MAX_ACTIVE_BUY_OFFERS", 5) or 5)
    _smart_max_sell = int(getattr(cfg, "MAX_ACTIVE_SELL_OFFERS", 5) or 5)
    _smart_n_inner = 0
    _smart_n_mid = 0
    _smart_n_outer = 0
    _smart_n_extreme = 0
    _smart_inner = 0.0
    _smart_mid = 0.0
    _smart_outer = 0.0
    _smart_extreme = 0.0
    _smart_trade_size = 0.0
    _capital_plan = {}
    _n_final = 0
    _n_sell_cap = 0  # F64: CAT-backed sell capacity (set inside capital plan)

    if _avail_xch > 0 and _trading_xch >= (_MIN_OFFER_XCH * 2) and _target_n > 0:
        # Derive base size from trading capital — includes active + spares + headroom.
        # Two budgets:
        #   buy:  _trading_xch ≥ (n*_BUY_TIER_FACTOR  + _BUY_SPARE_OVERHEAD) * HEADROOM * base
        #   sell: _avail_cat   ≥ (n*_TIER_CAPITAL_FACTOR + _SPARE_OVERHEAD) * HEADROOM * (base/mid_price)
        # In normal mode buy/sell collapse to the same divisor.  In reverse-buy
        # mode the buy-side count distribution is flipped so its weighted sum
        # is much smaller — base can grow until the sell-side CAT budget binds.
        def _solve_base_xch(n):
            _den = max(
                1e-9, (n * _BUY_TIER_FACTOR + _BUY_SPARE_OVERHEAD) * _CP_HEADROOM_MULT
            )
            return _trading_xch / _den

        def _solve_base_cat(n):
            if not (mid_price and mid_price > 0 and _avail_cat > 0):
                return float("inf")
            _den = max(
                1e-9, (n * _TIER_CAPITAL_FACTOR + _SPARE_OVERHEAD) * _CP_HEADROOM_MULT
            )
            return float(
                _xch_value_for_cat_exact(_avail_cat, mid_price_decimal)
                / Decimal(str(_den))
            )

        def _solve_base(n):
            if active_buy_only:
                return _solve_base_xch(n)
            if active_sell_only:
                return _solve_base_cat(n)
            return min(_solve_base_xch(n), _solve_base_cat(n))

        from math import floor as _math_floor

        # A size solved for exactly n offers gives a capacity of n.0 minus
        # float noise; without this the int() floors below report n - 1.
        _CAPACITY_EPSILON = 1e-6

        _base_size = _solve_base(_target_n)

        # Enforce minimum floor — reduce n if needed.
        if _base_size < _MIN_OFFER_XCH:
            # Binding side: whichever solver gives the smaller base.
            _xch_units = _trading_xch / (_MIN_OFFER_XCH * _CP_HEADROOM_MULT)
            _n_xch = int(
                (_xch_units - _BUY_SPARE_OVERHEAD) / max(1e-9, _BUY_TIER_FACTOR)
            )
            if (
                liquidity_mode != "buy_only"
                and mid_price
                and mid_price > 0
                and _avail_cat > 0
            ):
                _cat_units = float(
                    _xch_value_for_cat_exact(_avail_cat, mid_price_decimal)
                    / Decimal(str(_MIN_OFFER_XCH * _CP_HEADROOM_MULT))
                )
                _n_cat = int(
                    (_cat_units - _SPARE_OVERHEAD) / max(1e-9, _TIER_CAPITAL_FACTOR)
                )
                _target_n = max(2, min(_n_xch, _n_cat))
            else:
                _target_n = max(2, _n_xch)
            _base_size = _solve_base(_target_n)

        # XCH-backed buy capacity at the trial base size.
        _n_buy = _target_n
        if _base_size > 0:
            _xch_units_avail = _trading_xch / _base_size
            _n_buy = max(
                0,
                int(
                    (_xch_units_avail / _CP_HEADROOM_MULT - _BUY_SPARE_OVERHEAD)
                    / max(1e-9, _BUY_TIER_FACTOR)
                    + _CAPACITY_EPSILON
                ),
            )
            _n_buy = max(1, min(_target_n, _n_buy))

        # CAT-backed sell capacity at the trial base size.
        _n_sell = _target_n
        if (
            liquidity_mode != "buy_only"
            and mid_price
            and mid_price > 0
            and _avail_cat > 0
            and _base_size > 0
        ):
            _cat_base = float(_cat_units_for_xch_exact(_base_size, mid_price_decimal))
            if _cat_base > 0:
                _cat_units_avail = _avail_cat / _cat_base
                _n_sell = max(
                    0,
                    int(
                        (_cat_units_avail / _CP_HEADROOM_MULT - _SPARE_OVERHEAD)
                        / max(1e-9, _TIER_CAPITAL_FACTOR)
                        + _CAPACITY_EPSILON
                    ),
                )
        elif _avail_cat <= 0:
            _n_sell = 0

        # In two-sided mode, keep the same depth on both sides.
        if active_buy_only:
            _n_final = max(1, _n_buy)
        elif active_sell_only:
            _n_final = max(1, _n_sell)
        else:
            _n_final = max(1, min(_n_buy, _n_sell)) if _n_sell > 0 else max(1, _n_buy)

        # Recalculate base size with agreed n (uses the binding constraint).
        # Round DOWN: rounding the solved size up by a fraction of a mojo-XCH
        # made the capacity re-check below come out one offer short.
        _base_size = max(
            _MIN_OFFER_XCH, _math_floor(_solve_base(_n_final) * 10000) / 10000
        )

        # Re-check CAT capacity against the definitive final base_size.
        if (
            liquidity_mode != "buy_only"
            and mid_price
            and mid_price > 0
            and _base_size > 0
        ):
            _cat_per_offer_final = float(
                _cat_units_for_xch_exact(_base_size, mid_price_decimal)
            )
            if _cat_per_offer_final > 0:
                _cat_units_avail = _avail_cat / _cat_per_offer_final
                _n_sell = max(
                    0,
                    int(
                        (_cat_units_avail / _CP_HEADROOM_MULT - _SPARE_OVERHEAD)
                        / max(1e-9, _TIER_CAPITAL_FACTOR)
                        + _CAPACITY_EPSILON
                    ),
                )
        _n_sell_cap = _n_sell  # definitive CAT-backed sell capacity

        # Distribute offers across tiers; mid absorbs rounding remainder
        _n_inner = max(1, round(_n_final * _count_dist[0]))
        _n_outer = (
            max(0, round(_n_final * _count_dist[2]))
            if _n_final >= 4 and _max_tiers >= 3
            else 0
        )
        _n_extreme = (
            max(0, round(_n_final * _count_dist[3]))
            if _n_final >= 5 and _max_tiers == 4
            else 0
        )
        _n_mid = max(1, _n_final - _n_inner - _n_outer - _n_extreme)

        _smart_trade_size = _base_size
        _smart_max_buy = _n_final
        _smart_max_sell = _n_final
        _smart_n_inner = _n_inner
        _smart_n_mid = _n_mid
        _smart_n_outer = _n_outer
        _smart_n_extreme = _n_extreme
        _smart_inner = round(_base_size * _size_mults[0], 4)
        _smart_mid = round(_base_size * _size_mults[1], 4)
        _smart_outer = round(_base_size * _size_mults[2], 4) if _max_tiers >= 3 else 0.0
        _smart_extreme = (
            round(_base_size * _size_mults[3], 4) if _max_tiers == 4 else 0.0
        )

        # ── RISK PROFILE: offer count + tier sizes ─────────────────────────
        # max_offers_mult controls how many offers the bot maintains.
        # It is applied to both the capital-plan count (_n_final base) AND the
        # config value so coin prep, spares, and active-offer limits are aligned.
        # capital_mult already shrank _trading_xch → smaller per-offer sizes.
        # Combining both: conservative = fewer AND smaller offers.
        if _rp["max_offers_mult"] != 1.0:
            _adj_n = max(1, round(_n_final * _rp["max_offers_mult"]))
            _smart_max_buy = _adj_n
            _smart_max_sell = _adj_n
            # Re-derive tier counts from the adjusted total
            _smart_n_inner = max(1, round(_adj_n * _count_dist[0]))
            _smart_n_outer = (
                max(0, round(_adj_n * _count_dist[2]))
                if _adj_n >= 4 and _max_tiers >= 3
                else 0
            )
            _smart_n_extreme = (
                max(0, round(_adj_n * _count_dist[3]))
                if _adj_n >= 5 and _max_tiers == 4
                else 0
            )
            _smart_n_mid = max(
                1, _adj_n - _smart_n_inner - _smart_n_outer - _smart_n_extreme
            )
        if _rp["inner_tier_mult"] != 1.0:
            # Inner has its own mult — most-filled tier, most impact on capital use.
            # Cap at what the remaining trading XCH can actually fund for inner slots.
            _inner_cap = round(_trading_xch / max(1, _smart_n_inner), 4)
            _smart_inner = min(
                _inner_cap, round(_smart_inner * _rp["inner_tier_mult"], 4)
            )
        if _rp["tier_size_mult"] != 1.0:
            # Mid/outer/extreme scaled together — inner already handled above.
            # Floor at _MIN_OFFER_XCH so we don't create unplaceable offers.
            _tsm = _rp["tier_size_mult"]
            _smart_mid = (
                max(_MIN_OFFER_XCH, round(_smart_mid * _tsm, 4))
                if _smart_mid > 0
                else 0.0
            )
            _smart_outer = (
                max(_MIN_OFFER_XCH, round(_smart_outer * _tsm, 4))
                if _smart_outer > 0
                else 0.0
            )
            _smart_extreme = (
                max(_MIN_OFFER_XCH, round(_smart_extreme * _tsm, 4))
                if _smart_extreme > 0
                else 0.0
            )

        # F63 (2026-04-10): apply price shock spare floor now that tier
        # counts are finalized. Each tier gets at least ceil(live×0.5) spares
        # so the rolling wave requote can start its first batch immediately.
        if _apply_shock_floor:
            _pre_shock = (_spare_inner, _spare_mid, _spare_outer, _spare_extreme)
            _spare_inner = (
                max(_spare_inner, _math_spare.ceil(_smart_n_inner * 0.5))
                if _smart_n_inner > 0
                else _spare_inner
            )
            _spare_mid = (
                max(_spare_mid, _math_spare.ceil(_smart_n_mid * 0.5))
                if _smart_n_mid > 0
                else _spare_mid
            )
            _spare_outer = (
                max(_spare_outer, _math_spare.ceil(_smart_n_outer * 0.5))
                if _smart_n_outer > 0
                else _spare_outer
            )
            _spare_extreme = (
                max(_spare_extreme, _math_spare.ceil(_smart_n_extreme * 0.5))
                if _smart_n_extreme > 0
                else _spare_extreme
            )
            _post_shock = (_spare_inner, _spare_mid, _spare_outer, _spare_extreme)
            if _pre_shock != _post_shock:
                print(
                    f"[SMART_DEFAULTS] Price shock spare floor applied: "
                    f"inner {_pre_shock[0]}->{_post_shock[0]}, "
                    f"mid {_pre_shock[1]}->{_post_shock[1]}, "
                    f"outer {_pre_shock[2]}->{_post_shock[2]}, "
                    f"extreme {_pre_shock[3]}->{_post_shock[3]}"
                )

        # Hard cap _smart_max_sell to what the available CAT can actually fund.
        # Risk-profile adjustments (max_offers_mult) may have pushed _smart_max_sell
        # above _n_sell_cap; clamp it back down.  _n_sell_cap was computed against
        # the final base_size so this is the definitive, accurate limit.
        if _smart_max_sell > _n_sell_cap:
            _smart_max_sell = _n_sell_cap

        # ── PRICE SHOCK SPARE BUFFER (Fix G, 2026-04-10) ──────────────────
        # During a price shock the entire one-side ladder gets requoted.
        # The rolling wave needs at least 50% of each tier's live count
        # available as spare coins so replacement offers can start creating
        # immediately without waiting for coin prep.  Take the MAX of
        # (fill-rate spares, price-shock spares) for each tier.
        import math as _math_g

        _shock_inner = _math_g.ceil(_smart_n_inner * 0.5)
        _shock_mid = _math_g.ceil(_smart_n_mid * 0.5)
        _shock_outer = _math_g.ceil(_smart_n_outer * 0.5)
        _shock_extreme = _math_g.ceil(_smart_n_extreme * 0.5)
        if _shock_inner > _spare_inner:
            log_event(
                "info",
                "smart_spare_shock_buffer",
                f"Spare inner raised from {_spare_inner} to "
                f"{_shock_inner} for price shock resilience",
            )
            _spare_inner = _shock_inner
        if _shock_mid > _spare_mid:
            log_event(
                "info",
                "smart_spare_shock_buffer",
                f"Spare mid raised from {_spare_mid} to "
                f"{_shock_mid} for price shock resilience",
            )
            _spare_mid = _shock_mid
        if _shock_outer > _spare_outer and _smart_n_outer > 0:
            log_event(
                "info",
                "smart_spare_shock_buffer",
                f"Spare outer raised from {_spare_outer} to "
                f"{_shock_outer} for price shock resilience",
            )
            _spare_outer = _shock_outer
        if _shock_extreme > _spare_extreme and _smart_n_extreme > 0:
            log_event(
                "info",
                "smart_spare_shock_buffer",
                f"Spare extreme raised from {_spare_extreme} to "
                f"{_shock_extreme} for price shock resilience",
            )
            _spare_extreme = _shock_extreme

        # ── POST-SHOCK XCH BUDGET RECONCILIATION ───────────────────────────
        # The price-shock spare floor above may have raised spare counts AFTER
        # the capital-plan solver ran, so the solver's base_size was computed
        # with fewer spares than are now recommended. Re-check that
        # (active + new_spares) × base_size × headroom ≤ _trading_xch and
        # scale base_size down proportionally if not.
        _post_shock_spare_ovhd = (
            _spare_inner * _size_mults[0]
            + _spare_mid * _size_mults[1]
            + _spare_outer * _size_mults[2]
            + _spare_extreme * _size_mults[3]
        )
        _post_shock_total_xch = (
            (_n_final * _TIER_CAPITAL_FACTOR + _post_shock_spare_ovhd)
            * _CP_HEADROOM_MULT
            * _base_size
        )
        if _post_shock_total_xch > _trading_xch > 0:
            _rescale = _trading_xch / _post_shock_total_xch
            _base_size = max(_MIN_OFFER_XCH, round(_base_size * _rescale, 4))
            _smart_trade_size = _base_size
            _smart_inner = max(_MIN_OFFER_XCH, round(_base_size * _size_mults[0], 4))
            _smart_mid = max(_MIN_OFFER_XCH, round(_base_size * _size_mults[1], 4))
            _smart_outer = (
                max(_MIN_OFFER_XCH, round(_base_size * _size_mults[2], 4))
                if _max_tiers >= 3
                else 0.0
            )
            _smart_extreme = (
                max(_MIN_OFFER_XCH, round(_base_size * _size_mults[3], 4))
                if _max_tiers == 4
                else 0.0
            )
            print(
                f"[SMART_DEFAULTS] Post-shock XCH rescale ×{_rescale:.4f}: "
                f"base {_base_size:.4f} XCH, inner {_smart_inner:.4f} XCH"
            )

        # ── COIN-PREP CAT FEASIBILITY CLAMP ────────────────────────────────
        # The capital-plan solver may have been run when the token balance was
        # higher (or the price was higher), so the recommended tier sizes can
        # exceed what the current CAT balance can actually support for coin
        # prep.  Replicate the JS formula exactly so the settings we emit are
        # guaranteed to pass the coin-prep feasibility check in the frontend:
        #
        #   totalCatForCoinPrep = sum_tier:
        #       (n_live + n_spare) × round(max_cat_for_generated_tier_slot × headroom_mult)
        #
        # If the total exceeds avail_cat, scale ALL tier sizes down by the
        # ratio (avail_cat / total), then re-floor at _MIN_OFFER_XCH.
        if (
            liquidity_mode != "buy_only"
            and mid_price
            and mid_price > 0
            and _avail_cat > 0
        ):
            _cp_hm = 1.0 + (coin_prep_headroom_pct / 100.0)
            # Use the actual configured spares the frontend will build with.
            # PREVIOUSLY this also took max() against (live × 3) as a "what if
            # the user is on the recommended 2:1 spare template" defensive
            # check, but that doubled the CAT requirement and triggered a
            # ~50% scale-down even when the user had a much smaller custom
            # spare template (e.g. 11 spares for 24 live). The recommended
            # spare snap already lives in the frontend Recommended button —
            # if the user clicks it the spare counts arrive here updated, so
            # the defensive max is never needed.
            _total_cat_prep = _sell_ladder_cat_prep_total(
                mid_price=mid_price_decimal,
                spread_bps=base_spread_bps,
                min_edge_bps=inner_edge_bps,
                max_sell=_smart_max_sell,
                tier_counts={
                    "inner": _smart_n_inner,
                    "mid": _smart_n_mid,
                    "outer": _smart_n_outer,
                    "extreme": _smart_n_extreme,
                },
                tier_spares={
                    "inner": _spare_inner,
                    "mid": _spare_mid,
                    "outer": _spare_outer,
                    "extreme": _spare_extreme,
                },
                tier_sizes_xch={
                    "inner": _smart_inner,
                    "mid": _smart_mid,
                    "outer": _smart_outer,
                    "extreme": _smart_extreme,
                },
                headroom_mult=_cp_hm,
            )
            # F55 (2026-04-09): the frontend's coin-prep total includes
            # sniper CAT and the topup-pool CAT alongside the trading
            # tiers. Carve those holders OUT of the CAT budget here so the
            # trading-tier clamp leaves room for them.
            #
            # F77 (2026-04-17): removed the separate `* 0.85` safety factor.
            # It was double-counting the topup reservation (which is
            # already subtracted below as `_topup_cat_prep`), giving CAT
            # side only ~70% of balance for trading while XCH side uses
            # ~88%. The 15-25% topup-buffer is the explicit slack; no
            # additional hidden factor is needed. Result: CAT-side ladder
            # now deploys the same fraction of balance as the XCH side,
            # which matches user intent ("my CAT should be fully used").
            _sniper_cat_prep = (
                round((_smart_sniper_size / mid_price) * _cp_hm) * _smart_sniper_prep
                if mid_price > 0
                else 0
            )
            _topup_cat_prep = round(_topup_buffer_cat)
            # Match the XCH-side's implicit 2% safety margin (see
            # _safe_tier_budget = _tier_warning_budget * 0.98 below) so
            # both sides leave identical rounding-noise buffer.
            _cat_budget = max(
                0.0, _avail_cat * 0.98 - _sniper_cat_prep - _topup_cat_prep
            )
            if _total_cat_prep > _cat_budget:
                _cat_scale = _cat_budget / _total_cat_prep  # < 1.0
                _pre_scale_inner = _smart_inner
                _smart_inner = max(_MIN_OFFER_XCH, round(_smart_inner * _cat_scale, 4))
                _smart_mid = max(_MIN_OFFER_XCH, round(_smart_mid * _cat_scale, 4))
                _smart_outer = (
                    max(_MIN_OFFER_XCH, round(_smart_outer * _cat_scale, 4))
                    if _smart_outer > 0
                    else 0.0
                )
                _smart_extreme = (
                    max(_MIN_OFFER_XCH, round(_smart_extreme * _cat_scale, 4))
                    if _smart_extreme > 0
                    else 0.0
                )
                # _base_size is the reference "mid" size from which all tiers derive.
                # Scale it by the same ratio so the multiplier structure is preserved.
                _base_size = round(_base_size * _cat_scale, 4)
                _smart_trade_size = _base_size
                messages.append(
                    f"Sell offer sizes scaled down {(1 - _cat_scale) * 100:.0f}% "
                    f"({_pre_scale_inner:.4f} → {_smart_inner:.4f} XCH inner) "
                    f"so the {_smart_max_sell} sell offers fit your CAT balance. "
                    f"Coin prep would have needed ~{_total_cat_prep:,.0f} tokens, "
                    f"budget is {_cat_budget:,.0f} (85% of {_avail_cat:,.0f} available)."
                )
                print(
                    f"[SMART_DEFAULTS] CAT prep clamp triggered: scale={_cat_scale:.3f}, "
                    f"was {_total_cat_prep:,.0f} tokens, budget {_cat_budget:,.0f} "
                    f"(85% of {_avail_cat:,.0f} avail)"
                )
        # ── END COIN-PREP CAT FEASIBILITY CLAMP ────────────────────────────

        _cat_limited = bool(_n_sell_cap < _n_buy and mid_price and mid_price > 0)
        _strategy = (
            f"{_tier_style} {_max_tiers}-tier ladder · "
            + (
                f"{_smart_max_buy}B/{_smart_max_sell}S offers"
                if _cat_limited
                else f"{_n_final} offers/side"
            )
            + f" · {_trading_xch:.2f} XCH trading ({_trading_pct:.0f}%)"
            + (f" · {_pool_note}" if _pool_note else "")
        )
        _tier_label_full = f"{_tier_style} · {_max_tiers} tiers" + (
            f" · {_pool_note}" if _pool_note else ""
        )
        # Topup buffer: XCH NOT deployed into active offers.
        # This is the "topup pool" — large unbroken coins the topup worker
        # splits when a tier runs short.  We ALREADY carved out
        # _topup_buffer_reserve before computing _trading_xch, so the unused
        # XCH here equals (avail − fees − sniper − trading), which is the
        # reserved buffer plus any rounding crumbs.
        _topup_buffer_xch = max(
            0.0, round(_avail_xch - _fee_pool_xch - _sniper_pool_xch - _trading_xch, 4)
        )
        _largest_tier_xch = max(
            _smart_inner if _smart_inner > 0 else 0.0,
            _smart_mid if _smart_mid > 0 else 0.0,
            _smart_outer if _smart_outer > 0 else 0.0,
            _smart_extreme if _smart_extreme > 0 else 0.0,
            float(_MIN_OFFER_XCH),
        )
        # Aim for ≥2× the largest tier so the topup worker can split a full
        # replacement coin AND still have something to feed into the next
        # split.  If the 10% reservation isn't enough, top it up by reducing
        # _trading_xch (we already know base sizes — we just shrink the
        # pool, not the per-offer sizes, since the formula is fixed).
        _target_buffer = round(max(_topup_buffer_xch, _largest_tier_xch * 2), 4)
        # Don't let the buffer eat the entire trading budget — cap at 25% of
        # post-pools XCH so we always keep most capital working.
        _max_buffer_allowed = round(_post_pools_xch * 0.25, 4)
        if _target_buffer > _max_buffer_allowed:
            _target_buffer = _max_buffer_allowed
        if _target_buffer > _topup_buffer_xch:
            _extra_needed = round(_target_buffer - _topup_buffer_xch, 4)
            if _extra_needed > 0 and _trading_xch > _extra_needed:
                _trading_xch = round(_trading_xch - _extra_needed, 4)
                _topup_buffer_xch = round(_topup_buffer_xch + _extra_needed, 4)
                _trading_pct = (
                    round(_trading_xch / _avail_xch * 100, 1) if _avail_xch > 0 else 0.0
                )
        _topup_buffer_adequate = _topup_buffer_xch >= _largest_tier_xch * 2
        if _topup_buffer_adequate:
            messages.append(
                f"Topup buffer: {_topup_buffer_xch:.2f} XCH retained for reserve coin splits "
                f"(≥2× {_largest_tier_xch:.4f} largest tier ✓)"
            )
        else:
            messages.append(
                f"Topup buffer: {_topup_buffer_xch:.2f} XCH — low for reserve splits "
                f"(needs ≥{_largest_tier_xch * 2:.2f} XCH to reliably replenish "
                f"the largest tier). Consider reducing offer counts or tier sizes."
            )

        _capital_plan = {
            "total_xch": round(xch_spendable, 4),
            "xch_reserve": _xch_reserve,
            "cat_reserve": _cat_reserve,
            "available_xch": round(_avail_xch, 4),
            "available_cat": round(_avail_cat, 2),
            "fee_pool_xch": round(_fee_pool_xch, 4),
            "fee_pct": round(_FEE_PCT * 100, 1),
            "sniper_pool_xch": round(_sniper_pool_xch, 4),
            "sniper_pct": round(_SNIPER_PCT * 100, 1),
            "trading_xch": round(_trading_xch, 4),
            "trading_pct": _trading_pct,
            "topup_buffer_xch": _topup_buffer_xch,
            "topup_buffer_adequate": _topup_buffer_adequate,
            "largest_tier_xch": round(_largest_tier_xch, 4),
            "n_final": _n_final,
            "base_size": _base_size,
            "max_tiers": _max_tiers,
            "tier_label": _tier_label_full,
            "strategy": _strategy,
            "n_sell_limited_by_cat": _cat_limited,
        }
        messages.append(f"Strategy: {_strategy}")
        _tier_msg = (
            f"Tiers: inner {_n_inner}×{_smart_inner:.4f}"
            f" / mid {_n_mid}×{_smart_mid:.4f}"
        )
        if _n_outer > 0:
            _tier_msg += f" / outer {_n_outer}×{_smart_outer:.4f}"
        if _n_extreme > 0:
            _tier_msg += f" / extreme {_n_extreme}×{_smart_extreme:.4f}"
        messages.append(_tier_msg + " XCH")
        if _cat_limited_trading and _cat_xch_equiv is not None:
            # F55 (2026-04-09): drop the duplicate "X XCH stays in topup buffer"
            # number — it was computed differently from `_topup_buffer_xch`
            # above and produced a contradictory second figure in the same
            # log. The single source of truth is the "Topup buffer:" message
            # at line 7370 (uses _topup_buffer_xch — the final adjusted value).
            messages.append(
                f"CAT balance ({_avail_cat:.0f} tokens ≈ {_cat_xch_equiv:.2f} XCH) is smaller than XCH "
                f"trading budget — offer sizes matched to CAT value. "
                f"Unused XCH is held in the topup buffer above."
            )
    else:
        _capital_plan = {
            "total_xch": round(xch_spendable, 4),
            "xch_reserve": _xch_reserve,
            "cat_reserve": _cat_reserve,
            "available_xch": round(_avail_xch, 4),
            "available_cat": round(_avail_cat, 2),
            "insufficient": True,
        }
        if _avail_xch > 0:
            messages.append(
                f"Capital: {_avail_xch:.4f} XCH after reserve — "
                f"need at least {_MIN_OFFER_XCH * 2:.3f} XCH trading capital"
            )
        else:
            messages.append("Capital: no XCH available after reserve")

    # ═══ COIN PREP MULTIPLIER — recalculated from capital plan ═══
    # Now we have the capital plan values (_smart_trade_size, _smart_max_buy/sell,
    # _avail_xch, _avail_cat) so we can compute a meaningful multiplier.
    # The multiplier = how many times over the live ladder we can afford to pre-prep.
    # e.g. multiplier=1.0 means you have exactly enough capital to cover one live
    # ladder's worth of prepared coins; 2.0 means two layers; 0.5 means only half.
    coin_prep_multiplier = 1.0
    if _smart_trade_size > 0 and _smart_max_buy > 0 and _avail_xch > 0:
        # Compute tier-weighted XCH needed (not just flat trade_size × max_buy).
        # Inner coins are 2× trade size, mid=1×, outer=0.5×, extreme=0.2×.
        # Without tier weighting, the formula massively under-estimates and
        # produces a multiplier that is far higher than the wallet can sustain.
        try:
            from coin_manager import get_tier_distribution as _gtd_sd

            _sd_dist = _gtd_sd(_smart_max_buy)
            # Use the freshly-calculated smart sizes, NOT stale cfg values.
            # cfg.INNER_SIZE_XCH etc. still hold whatever was in .env before
            # Smart Defaults ran — reading them here produced multipliers
            # calculated against the OLD (larger) offer sizes, not the new ones.
            _tier_smart_sizes = {
                "inner": _smart_inner if _smart_inner > 0 else _smart_trade_size * 2.0,
                "mid": _smart_mid if _smart_mid > 0 else _smart_trade_size * 1.0,
                "outer": _smart_outer if _smart_outer > 0 else _smart_trade_size * 0.5,
                "extreme": _smart_extreme
                if _smart_extreme > 0
                else _smart_trade_size * 0.2,
            }
            _cp_xch_needed = 0.0
            for _st, _sc in _sd_dist.items():
                _st_size = _tier_smart_sizes.get(_st, _smart_trade_size * 0.2)
                _cp_xch_needed += _st_size * _sc * 2  # × 2 for both sides (buy + sell)
            _cp_xch_needed *= 1 + coin_prep_headroom_pct / 100.0
            if _cp_xch_needed <= 0:
                _cp_xch_needed = _smart_trade_size * _smart_max_buy
        except Exception:
            _cp_xch_needed = _smart_trade_size * _smart_max_buy

        _cp_cat_needed = 0.0
        if _smart_trade_size > 0 and _smart_max_sell > 0 and mid_price > 0:
            _cp_headroom_mult = 1 + (coin_prep_headroom_pct / 100.0)
            _cp_cat_needed = (
                float(_cat_units_for_xch_exact(_smart_trade_size, mid_price_decimal))
                * _cp_headroom_mult
                * _smart_max_sell
            )

        _cp_xch_mult = min(3.0, _avail_xch / _cp_xch_needed)
        _cp_cat_mult = 3.0
        if _cp_cat_needed > 0 and _avail_cat > 0:
            _cp_cat_mult = min(3.0, _avail_cat / _cp_cat_needed)

        _cp_raw = min(_cp_xch_mult, _cp_cat_mult)
        # Round to nearest 0.5, floor at 1.0 (never under-prep spares),
        # cap at 2.5 (beyond this the prep time exceeds practical benefit).
        coin_prep_multiplier = max(1.0, min(2.5, int(_cp_raw * 2) / 2.0))
        # ── RISK PROFILE: coin prep adjustment (additive, then re-round) ──
        if _rp["coin_prep_adj"] != 0.0:
            coin_prep_multiplier = max(
                1.0,
                min(
                    2.5, round((coin_prep_multiplier + _rp["coin_prep_adj"]) * 2) / 2.0
                ),
            )
        print(
            f"[SMART_DEFAULTS v2] Coin prep multiplier: {coin_prep_multiplier} "
            f"(xch_mult={_cp_xch_mult:.2f}, cat_mult={_cp_cat_mult:.2f}, "
            f"tier_xch_needed={_cp_xch_needed:.2f}, profile={_risk_profile_name})"
        )
    else:
        # No capital plan (insufficient funds) — use floor minimum
        coin_prep_multiplier = 1.0

    # ── Micro-wallet spread floor ──
    # For small trading capital, each blockchain tx fee is a significant % of each
    # fill. Widen the spread floor to ensure fees are always covered.
    # Thresholds are percentage-based — they scale naturally with any wallet size.
    if _avail_xch > 0 and _trading_xch > 0:
        if _trading_xch < 0.05:
            # Micro: < 0.05 XCH trading capital — fees eat virtually any fill
            _capital_spread_floor = 800  # 8% minimum
            if base_spread_bps < _capital_spread_floor:
                base_spread_bps = _capital_spread_floor
                messages.append(
                    f"Spread raised to {api_server._bps_to_pct(_capital_spread_floor)} "
                    f"(micro wallet — {_trading_xch:.4f} XCH trading capital, "
                    f"fees must be covered by spread)"
                )
        elif _trading_xch < 0.2:
            # Small: < 0.2 XCH trading capital — fees are a high % of each fill
            _capital_spread_floor = 600  # 6% minimum
            if base_spread_bps < _capital_spread_floor:
                base_spread_bps = _capital_spread_floor
                messages.append(
                    f"Spread raised to {api_server._bps_to_pct(_capital_spread_floor)} "
                    f"(small wallet — {_trading_xch:.4f} XCH trading capital)"
                )

    # ═══ BUY-SIDE REVERSAL (reverse-buy ladder only) ═════════════════════
    # Smart Settings computes _smart_n_*/_spare_* in SIZE-indexed semantics:
    # the largest count goes on the largest coin size (size_inner). That is
    # correct for the SELL side (slot inner = inner SIZE = most-active slot
    # = should have the most offers). The buy side uses the SAME position-
    # indexed count distribution as sell (inner=most, extreme=fewest)
    # regardless of BUY_LADDER_REVERSED. The reversal is in the SIZES
    # (inner position gets smallest size under reverse-buy), not the counts.
    # The launcher's _flip_tiers handles the position→size mapping for
    # coin prep, so putting the highest count at position inner (smallest
    # size) gives the correct capital allocation: many small coins, few
    # large coins.
    _buy_n_inner = _smart_n_inner
    _buy_n_mid = _smart_n_mid
    _buy_n_outer = _smart_n_outer
    _buy_n_extreme = _smart_n_extreme
    _buy_spare_inner = _spare_inner
    _buy_spare_mid = _spare_mid
    _buy_spare_outer = _spare_outer
    _buy_spare_extreme = _spare_extreme

    # ═══ HARD FEASIBILITY CHECK (mirror the launcher's pool formula) ═════
    # Compute the exact XCH pool the launcher will request, accounting for
    # the frontend swap + launcher flip + coin-size sizing. If the proposed
    # ladder doesn't fit the wallet's actual buy budget, scale ALL tier
    # sizes down so the launcher never has to invoke its emergency
    # auto-scaler (which silently drops tiers and confuses the user).
    #
    # The launcher's effective formula (after frontend swap → env → _flip_tiers)
    # collapses to: pool = sum_i((live[size_i] + spare[size_i]) × size_xch[i]) × headroom
    # where size_xch[i] = base_size × size_mults[i] = _smart_inner/_smart_mid/etc.
    if liquidity_mode != "sell_only" and _smart_inner > 0:
        # Position counts as the env will hold them (no frontend swap —
        # values go directly from API response → form inputs → .env).
        _env_buy_inner = _buy_n_inner + _buy_spare_inner
        _env_buy_mid = _buy_n_mid + _buy_spare_mid
        _env_buy_outer = _buy_n_outer + _buy_spare_outer
        _env_buy_extreme = _buy_n_extreme + _buy_spare_extreme
        # Launcher flip: position → coin SIZE
        if _buy_ladder_reversed:
            _size_inner_total = _env_buy_extreme  # slot extreme uses inner size
            _size_mid_total = _env_buy_outer
            _size_outer_total = _env_buy_mid
            _size_extreme_total = _env_buy_inner
        else:
            _size_inner_total = _env_buy_inner
            _size_mid_total = _env_buy_mid
            _size_outer_total = _env_buy_outer
            _size_extreme_total = _env_buy_extreme
        _buy_pool_xch = (
            _size_inner_total * _smart_inner
            + _size_mid_total * _smart_mid
            + _size_outer_total * _smart_outer
            + _size_extreme_total * _smart_extreme
        ) * _CP_HEADROOM_MULT
        # Budget the launcher will see: avail XCH minus the carve-outs
        # (fee pool + sniper pool + topup buffer).
        # F55 (2026-04-09): the topup buffer must be excluded from the
        # launcher budget — it is XCH HELD as unsplit reserve coins, not
        # capital available for trading-tier coin prep. Previously the
        # 10% topup buffer wasn't subtracted, so the launcher tried to
        # prep tier coins worth 95% of post_pools_xch on top of holding
        # the 10% topup buffer = 105% of post_pools_xch total. The
        # frontend's coin-prep preview correctly summed the parts and
        # threw a "Coin prep impossible" critical warning even though
        # Smart Settings claimed the plan fit.
        _launcher_buy_budget = max(
            0.0, _avail_xch - _fee_pool_xch - _sniper_pool_xch - _topup_buffer_xch
        )
        # F57 (2026-04-09): reduced from 5% to 2% safety margin so Smart
        # Settings can deploy more of the wallet's actual capacity. The 5%
        # margin was over-conservative — `_avail_xch` already excludes the
        # user's reserve and the topup buffer, both of which absorb any
        # transient locked-coin / rounding noise. The 2% margin is enough
        # to handle wallet RPC quantization at the mojo level.
        _launcher_buy_budget *= 0.98
        if _buy_pool_xch > _launcher_buy_budget and _buy_pool_xch > 0:
            _buy_scale = _launcher_buy_budget / _buy_pool_xch
            _pre_inner = _smart_inner
            _smart_inner = max(_MIN_OFFER_XCH, round(_smart_inner * _buy_scale, 4))
            _smart_mid = max(_MIN_OFFER_XCH, round(_smart_mid * _buy_scale, 4))
            _smart_outer = (
                max(_MIN_OFFER_XCH, round(_smart_outer * _buy_scale, 4))
                if _smart_outer > 0
                else 0.0
            )
            _smart_extreme = (
                max(_MIN_OFFER_XCH, round(_smart_extreme * _buy_scale, 4))
                if _smart_extreme > 0
                else 0.0
            )
            _smart_trade_size = round(_smart_trade_size * _buy_scale, 4)
            messages.append(
                f"Buy ladder sizes scaled down {(1 - _buy_scale) * 100:.0f}% "
                f"({_pre_inner:.4f} → {_smart_inner:.4f} XCH inner) "
                f"so coin prep + topup buffer fits the wallet. "
                f"Unscaled buy pool would have been {_buy_pool_xch:.2f} XCH; "
                f"budget after fees, sniper and topup buffer is {_launcher_buy_budget:.2f} XCH."
            )
            print(
                f"[SMART_DEFAULTS] Buy pool clamp triggered: scale={_buy_scale:.3f}, "
                f"was {_buy_pool_xch:.2f} XCH, budget {_launcher_buy_budget:.2f} XCH "
                f"(reverse-buy={_buy_ladder_reversed})"
            )

    # ═══ TIER-AWARE "TIGHT ALLOCATION" GUARD (F57 2026-04-09) ════════════
    # The GUI's checkReserveWarnings() now (post-F57) computes the SUM of
    # tier_count × tier_size across all four tiers — the true XCH the buy
    # ladder will lock — and warns if `tier_sum + reserve > 0.9 × balance`.
    #
    # Smart Settings has to keep the same total below that bar, otherwise
    # the warning fires the moment the GUI form re-validates after Smart
    # Settings populates it. Anchor against the ACTUAL ladder sum (not the
    # base × max_buy flat overcount that the previous F56 used) so we can
    # use the wallet's full capacity instead of leaving 30%+ idle.
    #
    # Reserve-percentage handling:
    #   • 0%   → 90%   proportional clamp using the actual tier sum;
    #                  trade size always stays positive
    #   • ≥ 90%        math is impossible (any offer trips the warning) →
    #                  drop buy offers entirely so the warning is correctly
    #                  suppressed (only fires when max_buy > 0)
    if (
        liquidity_mode != "sell_only"
        and xch_spendable > 0
        and _smart_max_buy > 0
        and "_smart_trade_size" in dir()
        and _smart_trade_size > 0
    ):
        _tier_warning_budget = max(0.0, 0.9 * xch_spendable - _xch_reserve)
        # 2% safety margin — leaves room for rounding noise after the GUI
        # populates the form. The previous 12% margin was over-conservative
        # because it assumed the GUI used the flat overcount; with F57 the
        # GUI uses the same actual sum we compute here, so we can target
        # much closer to the true threshold.
        _safe_tier_budget = _tier_warning_budget * 0.98

        # F57c (2026-04-09): compute the BUY-side live ladder XCH.
        #
        # The clamp exists to keep the GUI "Tight allocation" warning quiet.
        # That warning checks buy_ladder + xch_reserve ≤ 0.9 × balance — so
        # we need the BUY-side sum here, not the sell-side sum.
        #
        # Under reverse-buy, the buy ladder is NOT symmetric with the sell
        # ladder in XCH terms — the buy side uses MANY small coins at the
        # most-active positions (position inner/mid) and FEW large coins
        # at the least-active positions (position extreme). That means the
        # total XCH is LESS than the sell side's CAT-equivalent.
        #
        # Correct pairing under reverse-buy:
        #   position inner (count = 42%)  uses SIZE extreme  (smallest coin)
        #   position mid   (count = 30%)  uses SIZE outer
        #   position outer (count = 20%)  uses SIZE mid
        #   position extreme (count = 8%) uses SIZE inner    (largest coin)
        #
        # Without reverse-buy the pairing is the identity (position inner
        # uses size inner, etc.) so the two branches give the same sum.
        #
        # Previous versions of this clamp used the sell-side sum
        # (_smart_n_inner × _smart_inner + ...) as if it were the buy sum.
        # That made it clamp at a number roughly 2× larger than the real
        # buy capacity on typical tokens, which starved the ladder of ~15
        # XCH of avail capital under reverse-buy.
        if _buy_ladder_reversed:
            _ladder_sum = (
                _smart_n_inner * _smart_extreme  # pos inner × size extreme
                + _smart_n_mid * _smart_outer  # pos mid   × size outer
                + _smart_n_outer * _smart_mid  # pos outer × size mid
                + _smart_n_extreme * _smart_inner  # pos extreme × size inner
            )
        else:
            _ladder_sum = (
                _smart_n_inner * _smart_inner
                + _smart_n_mid * _smart_mid
                + _smart_n_outer * _smart_outer
                + _smart_n_extreme * _smart_extreme
            )

        # Practical floor: a buy offer below this XCH is below Dexie's display
        # threshold and not worth a taker's fee.
        _PRACTICAL_MIN_BASE = max(_MIN_OFFER_XCH * 2, 0.01)

        if _tier_warning_budget <= 0:
            # Reserve is at or above 90% of the wallet — no positive trade
            # size lets the warning stay quiet. Drop buy offers entirely so
            # the warning correctly does not fire (it only checks max_buy > 0).
            _pre_max_buy = _smart_max_buy
            _smart_max_buy = 0
            messages.append(
                f"Reserve ({_xch_reserve:.2f} XCH) is ≥ 90% of total wallet. "
                f"Buy offers dropped to 0 — the wallet has no headroom for "
                f"buy-side allocation. Lower the reserve to enable buying."
            )
            print(
                f"[SMART_DEFAULTS] Reserve ≥ 90% of wallet: dropped buy offers "
                f"({_pre_max_buy} → 0). reserve={_xch_reserve:.2f}, "
                f"xch_spendable={xch_spendable:.2f}"
            )
        elif (
            _ladder_sum > _safe_tier_budget
            and _safe_tier_budget > 0
            and _ladder_sum > 0
        ):
            _tier_scale = _safe_tier_budget / _ladder_sum
            _pre_tier_inner = _smart_inner if _smart_inner > 0 else _smart_trade_size
            _new_trade_size = round(_smart_trade_size * _tier_scale, 4)

            # If the proposed trade size would push the inner tier below the
            # practical floor, reduce max_buy instead so the remaining offers
            # can stay at a usable size.
            if _new_trade_size < _PRACTICAL_MIN_BASE and _PRACTICAL_MIN_BASE > 0:
                _new_max_buy = max(1, int(_safe_tier_budget / _PRACTICAL_MIN_BASE))
                _pre_max_buy = _smart_max_buy
                _smart_max_buy = _new_max_buy
                _smart_trade_size = round(_PRACTICAL_MIN_BASE, 4)
                if _smart_inner > 0:
                    _smart_inner = round(_smart_trade_size * 1.5, 4)
                if _smart_mid > 0:
                    _smart_mid = round(_smart_trade_size * 1.0, 4)
                if _smart_outer > 0:
                    _smart_outer = round(_smart_trade_size * 0.5, 4)
                if _smart_extreme > 0:
                    _smart_extreme = round(_smart_trade_size * 0.2, 4)
                messages.append(
                    f"High reserve ({_xch_reserve:.2f} XCH) — buy offers reduced "
                    f"from {_pre_max_buy} to {_smart_max_buy} so each remaining "
                    f"offer stays at a practical {_smart_trade_size:.4f} XCH."
                )
                print(
                    f"[SMART_DEFAULTS] Tier-sum clamp (max_buy reduction): "
                    f"max_buy {_pre_max_buy}→{_smart_max_buy}, "
                    f"trade_size→{_smart_trade_size:.4f} XCH, "
                    f"safe_budget={_safe_tier_budget:.2f} XCH"
                )
            else:
                _smart_trade_size = _new_trade_size
                if _smart_inner > 0:
                    _smart_inner = max(
                        _MIN_OFFER_XCH, round(_smart_inner * _tier_scale, 4)
                    )
                if _smart_mid > 0:
                    _smart_mid = max(_MIN_OFFER_XCH, round(_smart_mid * _tier_scale, 4))
                if _smart_outer > 0:
                    _smart_outer = max(
                        _MIN_OFFER_XCH, round(_smart_outer * _tier_scale, 4)
                    )
                if _smart_extreme > 0:
                    _smart_extreme = max(
                        _MIN_OFFER_XCH, round(_smart_extreme * _tier_scale, 4)
                    )
                messages.append(
                    f"Tier sizes scaled {(1 - _tier_scale) * 100:.0f}% "
                    f"({_pre_tier_inner:.4f} → {_smart_inner:.4f} XCH inner) "
                    f"so the buy ladder + reserve stays under 90% of wallet."
                )
                print(
                    f"[SMART_DEFAULTS] Tier-sum clamp: scale={_tier_scale:.3f}, "
                    f"ladder_sum={_ladder_sum:.2f} XCH, safe_budget={_safe_tier_budget:.2f} XCH "
                    f"(0.98 × ({0.9 * xch_spendable:.2f} − {_xch_reserve:.2f}))"
                )

            # Recompute trading_pct for the response to reflect the trim.
            # trading_xch = the ACTUAL buy-side ladder sum (reverse-buy aware).
            try:
                if _buy_ladder_reversed:
                    _trading_xch = round(
                        _smart_n_inner * _smart_extreme
                        + _smart_n_mid * _smart_outer
                        + _smart_n_outer * _smart_mid
                        + _smart_n_extreme * _smart_inner,
                        4,
                    )
                else:
                    _trading_xch = round(
                        _smart_n_inner * _smart_inner
                        + _smart_n_mid * _smart_mid
                        + _smart_n_outer * _smart_outer
                        + _smart_n_extreme * _smart_extreme,
                        4,
                    )
                _trading_pct = (
                    round(_trading_xch / _avail_xch * 100, 1) if _avail_xch > 0 else 0.0
                )
                if "_capital_plan" in dir() and isinstance(_capital_plan, dict):
                    _capital_plan["trading_xch"] = _trading_xch
                    _capital_plan["trading_pct"] = _trading_pct
            except Exception:
                pass
        else:
            # Already inside the budget — just refresh trading_xch in the
            # capital plan to reflect the actual ladder sum (more honest
            # number than the old "_trading_xch as base × max_buy estimate").
            try:
                _trading_xch = round(_ladder_sum, 4)
                _trading_pct = (
                    round(_trading_xch / _avail_xch * 100, 1) if _avail_xch > 0 else 0.0
                )
                if "_capital_plan" in dir() and isinstance(_capital_plan, dict):
                    _capital_plan["trading_xch"] = _trading_xch
                    _capital_plan["trading_pct"] = _trading_pct
            except Exception:
                pass

    # ═══ F62 (2026-04-09): PER-SIDE TIER SIZES ════════════════════════════
    # Up to this point `_smart_inner` / `_smart_mid` / `_smart_outer` /
    # `_smart_extreme` have been symmetric values shared between buy and
    # sell ladders (the CAT clamp, tight guard etc. all treat them as one
    # set). Under reverse-buy with a CAT-binding clamp, that symmetric
    # sizing shrinks the buy-side to half its actual capacity and leaves
    # huge amounts of XCH idle in the wallet.
    #
    # F62 runs AFTER all existing clamps complete. It:
    #   1. Treats the existing _smart_* values as the SELL-side output
    #      (which is correct — the CAT clamp sized them for the CAT budget)
    #   2. Computes an INDEPENDENT buy base_size from the saved
    #      _orig_xch_budget so the BUY side fully consumes its own balance
    #   3. Emits position-semantic BUY_*_SIZE_XCH and SELL_*_SIZE_XCH fields
    #      alongside the legacy shared fields (kept in sync with SELL for
    #      backward compat with anything that hasn't been migrated to the
    #      per-side helpers yet)
    #
    # Guards: the HARD FEASIBILITY CHECK and TIGHT ALLOCATION GUARD above
    # both check the buy pool against _smart_inner (sell values). Under
    # F62, _smart_buy_* may be LARGER than _smart_inner, so the guard
    # above was checking a smaller number than the actual buy pool. That
    # means the guard is LENIENT under F62. We must re-verify here with
    # the actual buy sizes before accepting the solution.
    _smart_buy_inner = _smart_inner
    _smart_buy_mid = _smart_mid
    _smart_buy_outer = _smart_outer
    _smart_buy_extreme = _smart_extreme
    _smart_sell_inner = _smart_inner
    _smart_sell_mid = _smart_mid
    _smart_sell_outer = _smart_outer
    _smart_sell_extreme = _smart_extreme
    if _orig_xch_budget > 0 and _n_final > 0 and _smart_inner > 0 and _avail_xch > 0:
        # Solve for the biggest base that fits the XCH budget. The existing
        # `_solve_base_xch` uses `count_dist`-based `_BUY_TIER_FACTOR`
        # which is derived from the fractional target distribution
        # (0.42/0.30/0.20/0.08). After rounding to integer counts
        # (15/11/7/3), the ACTUAL ladder uses a slightly different tier
        # factor (0.6167 vs 0.614 for the typical n=36 case). That 0.4%
        # gap propagates to a ~0.17 XCH overshoot vs budget. Solving from
        # the ACTUAL integer counts eliminates the rounding gap and
        # guarantees the prep total stays at or below `_orig_xch_budget`.
        if _buy_ladder_reversed:
            # Reverse-buy: position inner uses smallest mult, etc.
            _buy_live_coeff = (
                _smart_n_inner * _size_mults[3]
                + _smart_n_mid * _size_mults[2]
                + _smart_n_outer * _size_mults[1]
                + _smart_n_extreme * _size_mults[0]
            )
            # Buy spare overhead uses position-semantic counts too
            _buy_spare_coeff = (
                _spare_inner * _size_mults[3]
                + _spare_mid * _size_mults[2]
                + _spare_outer * _size_mults[1]
                + _spare_extreme * _size_mults[0]
            )
        else:
            _buy_live_coeff = (
                _smart_n_inner * _size_mults[0]
                + _smart_n_mid * _size_mults[1]
                + _smart_n_outer * _size_mults[2]
                + _smart_n_extreme * _size_mults[3]
            )
            _buy_spare_coeff = (
                _spare_inner * _size_mults[0]
                + _spare_mid * _size_mults[1]
                + _spare_outer * _size_mults[2]
                + _spare_extreme * _size_mults[3]
            )
        _buy_denom = max(1e-9, (_buy_live_coeff + _buy_spare_coeff) * _CP_HEADROOM_MULT)
        # Apply a tiny safety margin (0.5%) to absorb downstream rounding
        # of individual tier sizes — base × mult gets rounded to 4 dp per
        # tier, and accumulating those errors can still push the total
        # ~0.02 XCH above the theoretical max otherwise.
        _buy_base_max = (_orig_xch_budget * 0.995) / _buy_denom
        _buy_base_max = max(_MIN_OFFER_XCH, _buy_base_max)

        # Position-semantic sizes: under reverse-buy, buy position inner
        # (tightest, closest to mid) uses the SMALLEST multiplier (0.25×),
        # buy position extreme (widest) uses the LARGEST (1.8×). Without
        # reverse-buy it matches the sell layout.
        if _buy_ladder_reversed:
            _smart_buy_inner = max(
                _MIN_OFFER_XCH, round(_buy_base_max * _size_mults[3], 4)
            )
            _smart_buy_mid = max(
                _MIN_OFFER_XCH, round(_buy_base_max * _size_mults[2], 4)
            )
            _smart_buy_outer = max(
                _MIN_OFFER_XCH, round(_buy_base_max * _size_mults[1], 4)
            )
            _smart_buy_extreme = max(
                _MIN_OFFER_XCH, round(_buy_base_max * _size_mults[0], 4)
            )
        else:
            _smart_buy_inner = max(
                _MIN_OFFER_XCH, round(_buy_base_max * _size_mults[0], 4)
            )
            _smart_buy_mid = max(
                _MIN_OFFER_XCH, round(_buy_base_max * _size_mults[1], 4)
            )
            _smart_buy_outer = max(
                _MIN_OFFER_XCH, round(_buy_base_max * _size_mults[2], 4)
            )
            _smart_buy_extreme = max(
                _MIN_OFFER_XCH, round(_buy_base_max * _size_mults[3], 4)
            )

        # Sell side: existing _smart_* values (already CAT-clamped correctly)
        _smart_sell_inner = _smart_inner
        _smart_sell_mid = _smart_mid
        _smart_sell_outer = _smart_outer
        _smart_sell_extreme = _smart_extreme

        # Recompute the actual live buy-ladder XCH so trading_xch /
        # trading_pct reflect the TRUE deployment (not the old sell-side
        # ladder sum).
        if _buy_ladder_reversed:
            _buy_live_xch = (
                _smart_n_inner * _smart_buy_inner
                + _smart_n_mid * _smart_buy_mid
                + _smart_n_outer * _smart_buy_outer
                + _smart_n_extreme * _smart_buy_extreme
            )
        else:
            _buy_live_xch = (
                _smart_n_inner * _smart_buy_inner
                + _smart_n_mid * _smart_buy_mid
                + _smart_n_outer * _smart_buy_outer
                + _smart_n_extreme * _smart_buy_extreme
            )
        _trading_xch = round(_buy_live_xch, 4)
        _trading_pct = (
            round(_trading_xch / _avail_xch * 100, 1) if _avail_xch > 0 else 0.0
        )
        if "_capital_plan" in dir() and isinstance(_capital_plan, dict):
            _capital_plan["trading_xch"] = _trading_xch
            _capital_plan["trading_pct"] = _trading_pct
            _capital_plan["buy_base_size"] = round(_buy_base_max, 4)
            _capital_plan["sell_base_size"] = round(_base_size, 4)
        messages.append(
            f"F62 asymmetric sizing: buy ladder = "
            f"{_buy_live_xch:.2f} XCH live ({_trading_pct:.0f}% of avail), "
            f"buy base {_buy_base_max:.4f} vs sell base {_base_size:.4f}"
        )
    # ═══ END PER-SIDE TIER SIZES ══════════════════════════════════════════

    # ═══ F66 FINAL BUY-SIDE XCH VERIFICATION ══════════════════════════════
    # Belt-and-suspenders check mirroring F65 (which does the same for CAT
    # sell side).  F62 computes _smart_buy_* from _orig_xch_budget, but
    # _launcher_buy_budget may be smaller because the 2× largest-tier topup
    # guard (line 8501) can increase _topup_buffer_xch AFTER _orig_xch_budget
    # was captured.  This guard recomputes the buy-side coin-prep total with
    # the F62 sizes and scales them down if they exceed the available budget.
    if liquidity_mode != "sell_only" and _smart_buy_inner > 0 and _avail_xch > 0:
        _f66_hm = 1.0 + (coin_prep_headroom_pct / 100.0)
        # Build (count, size) pairs in SLOT-indexed order.
        # Under reverse-buy the slot-indexed buy counts are position counts;
        # the corresponding sizes are already position-semantic too
        # (_smart_buy_inner = smallest size, used by position inner = many offers).
        _f66_tiers = [
            (_buy_n_inner + _buy_spare_inner, _smart_buy_inner),
            (_buy_n_mid + _buy_spare_mid, _smart_buy_mid),
        ]
        if _max_tiers >= 3 and _smart_buy_outer > 0:
            _f66_tiers.append((_buy_n_outer + _buy_spare_outer, _smart_buy_outer))
        if _max_tiers == 4 and _smart_buy_extreme > 0:
            _f66_tiers.append((_buy_n_extreme + _buy_spare_extreme, _smart_buy_extreme))
        _f66_tier_xch = sum(_cnt * _sx * _f66_hm for _cnt, _sx in _f66_tiers)

        # F83 (2026-05-17): after F62 computes independent BUY sizes,
        # `_topup_buffer_xch` may still be based on the earlier CAT-limited
        # symmetric ladder. In that case, all XCH not mirrored by CAT was
        # labelled "topup", so F66 protected most of the XCH balance and
        # crushed the buy ladder. Re-anchor topup to the operational target
        # before enforcing the final budget.
        _f66_largest_buy_tier = max(
            _smart_buy_inner,
            _smart_buy_mid if _smart_buy_mid > 0 else 0.0,
            _smart_buy_outer if _smart_buy_outer > 0 else 0.0,
            _smart_buy_extreme if _smart_buy_extreme > 0 else 0.0,
            float(_MIN_OFFER_XCH),
        )
        _f66_target_topup = round(
            max(_topup_buffer_reserve, _f66_largest_buy_tier * 2), 4
        )
        _f66_max_topup = round(_post_pools_xch * 0.25, 4)
        if _f66_max_topup > 0:
            _f66_target_topup = min(_f66_target_topup, _f66_max_topup)
        _f66_target_topup = max(
            0.0,
            min(_f66_target_topup, _avail_xch - _fee_pool_xch - _sniper_pool_xch),
        )
        if abs(_topup_buffer_xch - _f66_target_topup) > 0.0001:
            _f66_old_topup = _topup_buffer_xch
            _topup_buffer_xch = _f66_target_topup
            _topup_buffer_adequate = _topup_buffer_xch >= _f66_largest_buy_tier * 2
            messages.append(
                f"Topup buffer resized {_f66_old_topup:.2f} → {_topup_buffer_xch:.2f} XCH "
                f"after buy-side sizing so Smart Settings uses the live XCH balance."
            )
            print(
                f"[SMART_DEFAULTS] F66 topup rebalance: "
                f"{_f66_old_topup:.4f} → {_topup_buffer_xch:.4f} XCH "
                f"(largest_buy={_f66_largest_buy_tier:.4f}, "
                f"reserve={_topup_buffer_reserve:.4f})"
            )
            if "_capital_plan" in dir() and isinstance(_capital_plan, dict):
                _capital_plan["topup_buffer_xch"] = _topup_buffer_xch
                _capital_plan["topup_buffer_adequate"] = _topup_buffer_adequate
                _capital_plan["largest_tier_xch"] = round(_f66_largest_buy_tier, 4)

        # Budget: avail minus fixed carve-outs (fee pool, sniper pool, topup buffer).
        # Use the rebalanced topup buffer, not stale CAT-limited leftover XCH.
        _f66_budget = max(
            0.0,
            (_avail_xch - _fee_pool_xch - _sniper_pool_xch - _topup_buffer_xch) * 0.98,
        )
        if _f66_tier_xch > _f66_budget > 0:
            _f66_scale = _f66_budget / _f66_tier_xch
            _f66_old_inner = _smart_buy_inner
            _smart_buy_inner = max(
                _MIN_OFFER_XCH, round(_smart_buy_inner * _f66_scale, 4)
            )
            _smart_buy_mid = max(_MIN_OFFER_XCH, round(_smart_buy_mid * _f66_scale, 4))
            _smart_buy_outer = (
                max(_MIN_OFFER_XCH, round(_smart_buy_outer * _f66_scale, 4))
                if _smart_buy_outer > 0
                else 0.0
            )
            _smart_buy_extreme = (
                max(_MIN_OFFER_XCH, round(_smart_buy_extreme * _f66_scale, 4))
                if _smart_buy_extreme > 0
                else 0.0
            )
            # Keep shared sizes in sync (pre-F62 callers read these).
            _smart_inner = _smart_buy_inner
            _smart_mid = _smart_buy_mid
            _smart_outer = _smart_buy_outer
            _smart_extreme = _smart_buy_extreme
            _smart_trade_size = _smart_buy_mid  # mid is the reference "base"
            messages.append(
                f"F66 buy-side XCH safety clamp: "
                f"inner {_f66_old_inner:.4f} → {_smart_buy_inner:.4f} "
                f"({_f66_scale * 100:.1f}% scale, tier prep "
                f"{_f66_tier_xch:.2f} → {_f66_budget:.2f} XCH budget)"
            )
            print(
                f"[SMART_DEFAULTS] F66 XCH safety clamp: "
                f"inner {_f66_old_inner:.4f} → {_smart_buy_inner:.4f}, "
                f"tier_xch {_f66_tier_xch:.2f} → budget {_f66_budget:.2f}"
            )
        _f66_live_xch = (
            _buy_n_inner * _smart_buy_inner
            + _buy_n_mid * _smart_buy_mid
            + ((_buy_n_outer * _smart_buy_outer) if _max_tiers >= 3 else 0.0)
            + ((_buy_n_extreme * _smart_buy_extreme) if _max_tiers == 4 else 0.0)
        )
        _trading_xch = round(_f66_live_xch, 4)
        _trading_pct = round(_trading_xch / _avail_xch * 100, 1)
        if "_capital_plan" in dir() and isinstance(_capital_plan, dict):
            _capital_plan["trading_xch"] = _trading_xch
            _capital_plan["trading_pct"] = _trading_pct
            _capital_plan["topup_buffer_xch"] = _topup_buffer_xch
            _capital_plan["topup_buffer_adequate"] = _topup_buffer_adequate
    # ═══ END F66 FINAL BUY-SIDE XCH VERIFICATION ══════════════════════════

    # ═══ F64 (2026-04-12): SELL-SIDE INDEPENDENT SIZING ═════════════════
    # Mirror of F62 (which gives the buy side independent *sizes* from the
    # XCH budget).  F64 handles the reverse: when the CAT balance can fund
    # larger sell offers than the XCH-constrained symmetric base_size,
    # compute independent sell tier sizes from the CAT-side budget so the
    # sell ladder deploys the full CAT capacity.
    #
    # Without F64, sell offer sizes are locked to `_base_size` which is
    # min(XCH, CAT) constrained.  When XCH is the bottleneck, sell offers
    # are artificially small and excess CAT sits idle in the wallet.
    #
    # Approach:
    #   1. Compute the sell-side CAT budget in XCH-equiv (same carve-outs
    #      as the coin-prep feasibility clamp: 85% minus sniper & topup)
    #   2. Derive the largest sell base_size that fits this budget
    #   3. If sell_base > symmetric base (>5% larger), compute independent
    #      sell tier sizes from the sell base
    #   4. Optionally expand sell count if CAT still has excess capacity
    # ──────────────────────────────────────────────────────────────────────
    _sell_n_inner = _smart_n_inner
    _sell_n_mid = _smart_n_mid
    _sell_n_outer = _smart_n_outer
    _sell_n_extreme = _smart_n_extreme
    _sell_spare_inner = _spare_inner
    _sell_spare_mid = _spare_mid
    _sell_spare_outer = _spare_outer
    _sell_spare_extreme = _spare_extreme

    if (
        _avail_cat > 0
        and mid_price
        and mid_price > 0
        and _smart_sell_inner > 0
        and _n_final > 0
    ):
        # ── Step 1: Compute sell-side CAT budget in XCH-equiv ──
        # Mirror the XCH approach: avail − carve-outs.
        # XCH side uses _orig_xch_budget = _post_pools_xch − topup.
        # CAT side:     _f64 budget  = avail_cat × 0.98 − sniper − topup.
        # The 2% margin absorbs price drift between Smart Settings
        # computation and the frontend coin-prep preview (which uses
        # the LIVE mid_price — even a ~1.5% drop increases per-coin
        # token amounts enough to overshoot the balance).
        _cp_hm_f64 = 1.0 + (coin_prep_headroom_pct / 100.0)
        _sniper_cat_tokens = (
            round((_smart_sniper_size / mid_price) * _cp_hm_f64) * _smart_sniper_prep
            if _smart_sniper_size > 0
            else 0
        )
        _topup_cat_tokens = round(_avail_cat * _TOPUP_BUFFER_PCT)
        _f64_cat_budget_tokens = max(
            0.0, _avail_cat * 0.98 - _sniper_cat_tokens - _topup_cat_tokens
        )
        _f64_sell_budget_xch = float(
            _xch_value_for_cat_exact(_f64_cat_budget_tokens, mid_price_decimal)
        )

        if _f64_sell_budget_xch > 0:
            # ── Step 2: Derive the largest sell base that fits ──
            # Sell side is not reversed — position inner = size inner.
            _sell_live_coeff = (
                _smart_n_inner * _size_mults[0]
                + _smart_n_mid * _size_mults[1]
                + _smart_n_outer * _size_mults[2]
                + _smart_n_extreme * _size_mults[3]
            )
            _sell_spare_coeff = (
                _spare_inner * _size_mults[0]
                + _spare_mid * _size_mults[1]
                + _spare_outer * _size_mults[2]
                + _spare_extreme * _size_mults[3]
            )
            _sell_denom = max(1e-9, (_sell_live_coeff + _sell_spare_coeff) * _cp_hm_f64)
            # 0.5% safety margin (same as F62) absorbs per-tier rounding.
            _sell_base_max = (_f64_sell_budget_xch * 0.995) / _sell_denom
            _sell_base_max = max(_MIN_OFFER_XCH, _sell_base_max)

            # ── Step 3: Apply if meaningfully larger (>5%) ──
            if _sell_base_max > _base_size * 1.05:
                _f64_old_sell_inner = _smart_sell_inner

                # Helper: compute tier sizes from a base, then verify the
                # actual prep total using the generated sell-slot prices.
                # Returns (sizes_dict, total_cat_tokens).
                def _f64_size_and_verify(base):
                    si = max(_MIN_OFFER_XCH, round(base * _size_mults[0], 4))
                    sm = max(_MIN_OFFER_XCH, round(base * _size_mults[1], 4))
                    so = (
                        max(_MIN_OFFER_XCH, round(base * _size_mults[2], 4))
                        if _max_tiers >= 3 and _smart_sell_outer > 0
                        else _smart_sell_outer
                    )
                    se = (
                        max(_MIN_OFFER_XCH, round(base * _size_mults[3], 4))
                        if _max_tiers == 4 and _smart_sell_extreme > 0
                        else _smart_sell_extreme
                    )
                    total = _sell_ladder_cat_prep_total(
                        mid_price=mid_price_decimal,
                        spread_bps=base_spread_bps,
                        min_edge_bps=inner_edge_bps,
                        max_sell=_smart_max_sell,
                        tier_counts={
                            "inner": _smart_n_inner,
                            "mid": _smart_n_mid,
                            "outer": _smart_n_outer,
                            "extreme": _smart_n_extreme,
                        },
                        tier_spares={
                            "inner": _spare_inner,
                            "mid": _spare_mid,
                            "outer": _spare_outer,
                            "extreme": _spare_extreme,
                        },
                        tier_sizes_xch={
                            "inner": si,
                            "mid": sm,
                            "outer": so,
                            "extreme": se,
                        },
                        headroom_mult=_cp_hm_f64,
                    )
                    return (si, sm, so, se), total

                _f64_sizes, _f64_total_cat = _f64_size_and_verify(_sell_base_max)

                # If the integer-rounded total overshoots the token budget,
                # binary-search for the largest base that fits.
                if _f64_total_cat > _f64_cat_budget_tokens:
                    _lo = _base_size  # known-safe (symmetric)
                    _hi = _sell_base_max  # known-over
                    for _ in range(30):  # converges in <20 iterations
                        _mid_b = (_lo + _hi) / 2.0
                        _, _mid_total = _f64_size_and_verify(_mid_b)
                        if _mid_total <= _f64_cat_budget_tokens:
                            _lo = _mid_b
                        else:
                            _hi = _mid_b
                    _f64_sizes, _f64_total_cat = _f64_size_and_verify(_lo)
                    _sell_base_max = _lo

                # Only apply if still meaningfully larger after the clamp
                if _sell_base_max > _base_size * 1.05:
                    _smart_sell_inner, _smart_sell_mid = _f64_sizes[0], _f64_sizes[1]
                    _smart_sell_outer, _smart_sell_extreme = (
                        _f64_sizes[2],
                        _f64_sizes[3],
                    )

                    # Also update legacy shared fields so pre-F62 callers see
                    # the sell-side values (shared = sell, as before).
                    _smart_inner = _smart_sell_inner
                    _smart_mid = _smart_sell_mid
                    _smart_outer = _smart_sell_outer
                    _smart_extreme = _smart_sell_extreme

                    # Sell live CAT deployment for reporting
                    _sell_live_xch = (
                        _smart_n_inner * _smart_sell_inner
                        + _smart_n_mid * _smart_sell_mid
                        + _smart_n_outer * _smart_sell_outer
                        + _smart_n_extreme * _smart_sell_extreme
                    )
                    _sell_cat_deployed = round(
                        float(
                            _cat_units_for_xch_exact(_sell_live_xch, mid_price_decimal)
                        ),
                        0,
                    )
                    _sell_cat_pct = (
                        round(_sell_cat_deployed / _avail_cat * 100, 1)
                        if _avail_cat > 0
                        else 0.0
                    )

                    if "_capital_plan" in dir() and isinstance(_capital_plan, dict):
                        _capital_plan["sell_base_size"] = round(_sell_base_max, 4)
                        _capital_plan["sell_budget_xch"] = round(
                            _f64_sell_budget_xch, 4
                        )
                    messages.append(
                        f"F64 sell sizing: sell base {_sell_base_max:.4f} XCH "
                        f"(vs symmetric {_base_size:.4f}) — "
                        f"inner {_f64_old_sell_inner:.4f} → "
                        f"{_smart_sell_inner:.4f} XCH, "
                        f"~{_f64_total_cat:,.0f}/{_f64_cat_budget_tokens:,.0f} "
                        f"CAT ({_sell_cat_pct:.0f}% of balance)"
                    )
                    print(
                        f"[SMART_DEFAULTS] F64 sell sizing: "
                        f"sell base {_sell_base_max:.4f} vs sym {_base_size:.4f}, "
                        f"inner {_f64_old_sell_inner:.4f} → "
                        f"{_smart_sell_inner:.4f}, "
                        f"~{_f64_total_cat:,.0f}/{_f64_cat_budget_tokens:,.0f} "
                        f"CAT ({_sell_cat_pct:.0f}%)"
                    )

        # ── Step 4: Count expansion (if CAT still has excess capacity) ──
        # After sizing up, check if the CAT can also support more sell
        # offers (e.g. _n_sell_cap > _smart_max_sell at the new sizes).
        # This handles the edge case where XCH and CAT have similar
        # per-offer capacity but the CAT can fund more total offers.
        if _n_sell_cap > _smart_max_sell and _smart_sell_inner > 0:
            import math as _math_f64

            _f64_expand_target = min(_n_sell_cap, _target_n)
            if _f64_expand_target > _smart_max_sell:
                _f64_old_sell_count = _smart_max_sell

                def _f64_distribute(n):
                    """Distribute n across tiers; return (counts, spares, cat)."""
                    ni = max(1, round(n * _count_dist[0]))
                    no = (
                        max(0, round(n * _count_dist[2]))
                        if n >= 4 and _max_tiers >= 3
                        else 0
                    )
                    ne = (
                        max(0, round(n * _count_dist[3]))
                        if n >= 5 and _max_tiers == 4
                        else 0
                    )
                    nm = max(1, n - ni - no - ne)
                    si = max(_spare_inner, _math_f64.ceil(ni * 0.5))
                    sm = max(_spare_mid, _math_f64.ceil(nm * 0.5))
                    so = (
                        max(_spare_outer, _math_f64.ceil(no * 0.5))
                        if no > 0
                        else _spare_outer
                    )
                    se = (
                        max(_spare_extreme, _math_f64.ceil(ne * 0.5))
                        if ne > 0
                        else _spare_extreme
                    )
                    cat = _sell_ladder_cat_prep_total(
                        mid_price=mid_price_decimal,
                        spread_bps=base_spread_bps,
                        min_edge_bps=inner_edge_bps,
                        max_sell=n,
                        tier_counts={
                            "inner": ni,
                            "mid": nm,
                            "outer": no,
                            "extreme": ne,
                        },
                        tier_spares={
                            "inner": si,
                            "mid": sm,
                            "outer": so,
                            "extreme": se,
                        },
                        tier_sizes_xch={
                            "inner": _smart_sell_inner,
                            "mid": _smart_sell_mid,
                            "outer": _smart_sell_outer,
                            "extreme": _smart_sell_extreme,
                        },
                        headroom_mult=_cp_hm_f64,
                    )
                    return (ni, nm, no, ne), (si, sm, so, se), cat

                _f64c, _f64s, _f64_cat = _f64_distribute(_f64_expand_target)
                if _f64_cat <= _f64_cat_budget_tokens:
                    _f64_expanded = _f64_expand_target
                else:
                    # Scale down to fit, then fine-tune upward
                    _f64_scale = _f64_cat_budget_tokens / max(1, _f64_cat)
                    _f64_expanded = max(
                        _smart_max_sell, int(_f64_expand_target * _f64_scale)
                    )
                    while _f64_expanded < _f64_expand_target:
                        _, _, _tc = _f64_distribute(_f64_expanded + 1)
                        if _tc <= _f64_cat_budget_tokens:
                            _f64_expanded += 1
                        else:
                            break
                    _f64c, _f64s, _f64_cat = _f64_distribute(_f64_expanded)

                if _f64_expanded > _f64_old_sell_count:
                    _smart_max_sell = _f64_expanded
                    _sell_n_inner = _f64c[0]
                    _sell_n_mid = _f64c[1]
                    _sell_n_outer = _f64c[2]
                    _sell_n_extreme = _f64c[3]
                    _sell_spare_inner = _f64s[0]
                    _sell_spare_mid = _f64s[1]
                    _sell_spare_outer = _f64s[2]
                    _sell_spare_extreme = _f64s[3]
                    messages.append(
                        f"F64 sell count: {_f64_old_sell_count} → "
                        f"{_f64_expanded} sell offers "
                        f"({_f64_cat:,.0f}/{_f64_cat_budget_tokens:,.0f} "
                        f"tokens)"
                    )
                    print(
                        f"[SMART_DEFAULTS] F64 sell count: "
                        f"{_f64_old_sell_count} → {_f64_expanded} "
                        f"(CAT: {_f64_cat:,.0f}/{_f64_cat_budget_tokens:,.0f})"
                    )

        # ── Update strategy if asymmetric ──
        if _smart_max_buy != _smart_max_sell or _smart_sell_inner != _smart_buy_inner:
            _strategy = (
                f"{_tier_style} {_max_tiers}-tier ladder · "
                f"{_smart_max_buy}B/{_smart_max_sell}S offers"
                f" · {_trading_xch:.2f} XCH trading ({_trading_pct:.0f}%)"
                + (f" · {_pool_note}" if _pool_note else "")
            )
            if "_capital_plan" in dir() and isinstance(_capital_plan, dict):
                _capital_plan["strategy"] = _strategy
    # ═══ END SELL-SIDE INDEPENDENT SIZING ═════════════════════════════════

    # ═══ DBX cap clamp (opt-in via the pre-prompt) ════════════════════════
    # When the user picks "Maximize DBX" before Smart Settings runs, clamp
    # the spread + requote so every tier of the resulting ladder lands
    # inside Dexie's incentive cap and stays reward-eligible. The cap is
    # the tighter of the two sides' caps (already computed in
    # _smart_dbx_defaults). Only applies if the calculated spread is wider
    # than the cap — otherwise the result already qualifies and we leave
    # everything alone. Keep this before F65 so the CAT budget verifier uses
    # the same final spread that gets returned to the GUI and worker.
    _dbx_defaults = _smart_dbx_defaults(asset_id)
    _dbx_cap_meta = _dbx_defaults if dbx_cap else None
    if dbx_cap and _dbx_cap_meta and _dbx_cap_meta.get("pair_incentivized"):
        _cap_bps = int(_dbx_cap_meta.get("dbx_max_spread_bps") or 0)
        if _cap_bps > 0:
            _orig_base = base_spread_bps
            if base_spread_bps > _cap_bps:
                base_spread_bps = _cap_bps
            if max_spread_bps > _cap_bps:
                max_spread_bps = _cap_bps
            if min_spread_bps > _cap_bps:
                min_spread_bps = _cap_bps
            # Requote scales with the (now tighter) spread so requotes
            # don't slingshot offers outside the cap. Floor at 25 bps so
            # we don't end up requoting on every micro-move.
            if _orig_base > _cap_bps and _orig_base > 0:
                _scale = Decimal(str(_cap_bps)) / Decimal(str(_orig_base))
                requote_bps = max(Decimal("25"), Decimal(str(requote_bps)) * _scale)

    # ═══ F65 FINAL SELL-SIDE CAT VERIFICATION ═════════════════════════════
    # Belt-and-suspenders check: compute the EXACT coin-prep total using
    # the same formula the frontend uses (tiers + sniper + topup), and
    # scale sell sizes down if the total exceeds _avail_cat.
    # This catches any overshoot regardless of origin: F64 budget drift,
    # rounding accumulation, mid_price movement, or future code changes.
    if (
        liquidity_mode != "buy_only"
        and _avail_cat > 0
        and mid_price
        and mid_price > 0
        and _smart_sell_inner > 0
    ):
        _f65_hm = 1.0 + (coin_prep_headroom_pct / 100.0)
        _f65_tier_cat = _sell_ladder_cat_prep_total(
            mid_price=mid_price_decimal,
            spread_bps=base_spread_bps,
            min_edge_bps=inner_edge_bps,
            max_sell=_smart_max_sell,
            tier_counts={
                "inner": _sell_n_inner,
                "mid": _sell_n_mid,
                "outer": _sell_n_outer,
                "extreme": _sell_n_extreme,
            },
            tier_spares={
                "inner": _sell_spare_inner,
                "mid": _sell_spare_mid,
                "outer": _sell_spare_outer,
                "extreme": _sell_spare_extreme,
            },
            tier_sizes_xch={
                "inner": _smart_sell_inner,
                "mid": _smart_sell_mid,
                "outer": _smart_sell_outer,
                "extreme": _smart_sell_extreme,
            },
            headroom_mult=_f65_hm,
        )
        _f65_sniper_cat = (
            round((_smart_sniper_size / mid_price) * _f65_hm) * _smart_sniper_prep
            if _smart_sniper_size > 0
            else 0
        )
        _f65_topup_cat = round(_topup_buffer_cat)
        _f65_total_cat = _f65_tier_cat + _f65_sniper_cat + _f65_topup_cat

        if _f65_total_cat > _avail_cat:
            # Overshoot!  Scale sell sizes down so the total fits.
            # Only tier sizes are adjustable — sniper and topup are fixed.
            _f65_tier_budget = max(1.0, _avail_cat - _f65_sniper_cat - _f65_topup_cat)
            _f65_scale = _f65_tier_budget / max(1.0, _f65_tier_cat)
            _f65_old_inner = _smart_sell_inner
            _smart_sell_inner = max(
                _MIN_OFFER_XCH, round(_smart_sell_inner * _f65_scale, 4)
            )
            _smart_sell_mid = max(
                _MIN_OFFER_XCH, round(_smart_sell_mid * _f65_scale, 4)
            )
            _smart_sell_outer = (
                max(_MIN_OFFER_XCH, round(_smart_sell_outer * _f65_scale, 4))
                if _smart_sell_outer > 0
                else 0.0
            )
            _smart_sell_extreme = (
                max(_MIN_OFFER_XCH, round(_smart_sell_extreme * _f65_scale, 4))
                if _smart_sell_extreme > 0
                else 0.0
            )
            # Keep shared sizes in sync (pre-F62 callers read these)
            _smart_inner = _smart_sell_inner
            _smart_mid = _smart_sell_mid
            _smart_outer = _smart_sell_outer
            _smart_extreme = _smart_sell_extreme

            # Verify the scaled sizes actually fit now.
            _f65_new_tier = _sell_ladder_cat_prep_total(
                mid_price=mid_price_decimal,
                spread_bps=base_spread_bps,
                min_edge_bps=inner_edge_bps,
                max_sell=_smart_max_sell,
                tier_counts={
                    "inner": _sell_n_inner,
                    "mid": _sell_n_mid,
                    "outer": _sell_n_outer,
                    "extreme": _sell_n_extreme,
                },
                tier_spares={
                    "inner": _sell_spare_inner,
                    "mid": _sell_spare_mid,
                    "outer": _sell_spare_outer,
                    "extreme": _sell_spare_extreme,
                },
                tier_sizes_xch={
                    "inner": _smart_sell_inner,
                    "mid": _smart_sell_mid,
                    "outer": _smart_sell_outer,
                    "extreme": _smart_sell_extreme,
                },
                headroom_mult=_f65_hm,
            )
            _f65_new_total = _f65_new_tier + _f65_sniper_cat + _f65_topup_cat
            if _f65_new_total > _avail_cat:
                _f65_per_sniper_cat = (
                    round((_smart_sniper_size / mid_price) * _f65_hm)
                    if _smart_sniper_size > 0
                    else 0
                )
                if _f65_per_sniper_cat > 0 and _smart_sniper_prep > 0:
                    _sniper_budget_cat = max(
                        0.0, _avail_cat - _f65_new_tier - _f65_topup_cat
                    )
                    _max_sniper_prep = int(_sniper_budget_cat // _f65_per_sniper_cat)
                    if _max_sniper_prep < _smart_sniper_prep:
                        _old_sniper_prep = _smart_sniper_prep
                        _smart_sniper_prep = max(0, _max_sniper_prep)
                        _sniper_pool_xch = round(
                            _smart_sniper_size * _smart_sniper_prep, 4
                        )
                        _f65_sniper_cat = _f65_per_sniper_cat * _smart_sniper_prep
                        _f65_new_total = (
                            _f65_new_tier + _f65_sniper_cat + _f65_topup_cat
                        )
                        if "_capital_plan" in dir() and isinstance(_capital_plan, dict):
                            _capital_plan["sniper_pool_xch"] = _sniper_pool_xch
                        messages.append(
                            f"CAT-side sniper pool capped: {_old_sniper_prep} -> "
                            f"{_smart_sniper_prep} coins so sniper, topup, and "
                            f"sell tiers fit the CAT balance."
                        )
                        print(
                            f"[SMART_DEFAULTS] F65 CAT sniper cap: "
                            f"{_old_sniper_prep} -> {_smart_sniper_prep}, "
                            f"total now {_f65_new_total:,.0f}/{_avail_cat:,.0f}"
                        )

                if _f65_new_total > _avail_cat and _f65_topup_cat > 0:
                    _old_topup_cat = _topup_buffer_cat
                    _f65_topup_cat = _cat_prep_units_floor(
                        _avail_cat - _f65_new_tier - _f65_sniper_cat
                    )
                    _topup_buffer_cat = float(_f65_topup_cat)
                    _f65_new_total = _f65_new_tier + _f65_sniper_cat + _f65_topup_cat
                    messages.append(
                        f"CAT topup budget capped: {_old_topup_cat:,.0f} -> "
                        f"{_topup_buffer_cat:,.0f} tokens so the coin-prep "
                        f"plan fits the CAT balance."
                    )
                    print(
                        f"[SMART_DEFAULTS] F65 CAT topup cap: "
                        f"{_old_topup_cat:,.0f} -> {_topup_buffer_cat:,.0f}, "
                        f"total now {_f65_new_total:,.0f}/{_avail_cat:,.0f}"
                    )
            messages.append(
                f"F65 sell-side CAT safety clamp: "
                f"inner {_f65_old_inner:.4f} → {_smart_sell_inner:.4f} "
                f"({_f65_scale * 100:.1f}% scale), "
                f"~{_f65_new_total:,.0f}/{_avail_cat:,.0f} CAT "
                f"(was {_f65_total_cat:,.0f} — overshoot of "
                f"{_f65_total_cat - _avail_cat:,.0f})"
            )
            print(
                f"[SMART_DEFAULTS] F65 CAT safety clamp: "
                f"inner {_f65_old_inner:.4f} → {_smart_sell_inner:.4f}, "
                f"total {_f65_total_cat:,.0f} → {_f65_new_total:,.0f} "
                f"(budget {_avail_cat:,.0f})"
            )
    # ═══ END F65 FINAL SELL-SIDE CAT VERIFICATION ═════════════════════════

    # Diagnostic dump — printed on every smart-defaults call so any
    # future coin-prep overshoot can be traced from the server log.
    print(
        f"[SMART_DEFAULTS] Capital summary: "
        f"spendable={xch_spendable:.4f} avail={_avail_xch:.4f} "
        f"fee={_fee_pool_xch:.4f} sniper={_sniper_pool_xch:.4f} "
        f"topup={_topup_buffer_xch:.4f} trading={_trading_xch:.4f} | "
        f"fills/day={fills_per_day:.2f} regime={regime} n_final={_n_final} "
        f"size_mults={tuple(round(m, 3) for m in _size_mults)} | "
        f"spares={_spare_inner}/{_spare_mid}/{_spare_outer}/{_spare_extreme} | "
        f"buy_sizes(F62)={_smart_buy_inner:.4f}/{_smart_buy_mid:.4f}/"
        f"{_smart_buy_outer:.4f}/{_smart_buy_extreme:.4f} | "
        f"sell_sizes={_smart_sell_inner:.4f}/{_smart_sell_mid:.4f}/"
        f"{_smart_sell_outer:.4f}/{_smart_sell_extreme:.4f} | "
        f"orig_xch_budget={_orig_xch_budget:.4f} "
        f"reversed={_buy_ladder_reversed}"
    )

    # ═══ Build response ═══
    # F78 (2026-04-18): *_bps fields now return integer basis points
    # matching the field name and the env units. Previously they returned
    # values divided by 100 (i.e. percent) which forced every consumer to
    # know about the inversion. The GUI's read path now does the /100 for
    # display only; the save path still × 100 (unchanged) — which together
    # round-trips correctly. Direct API callers can apply the response
    # straight to /api/config without conversion now.
    #
    # The AMM sniper is retired. Conservative opportunity orders are described
    # by the offer-book policy and reuse normal prepared tier coins.
    _sniper_auto = False

    _buy_depth = Decimal(str(orderbook.get("buy_depth_xch") or 0))
    _sell_depth = Decimal(str(orderbook.get("sell_depth_xch") or 0))
    _independent_depth = min(_buy_depth, _sell_depth)
    _offer_size_for_policy = Decimal(str(_smart_trade_size or _MIN_OFFER_XCH))
    _offer_book_policy = derive_offer_book_policy(
        risk_profile=_risk_profile_name,
        configured_offer_size_xch=_offer_size_for_policy,
        independent_depth_xch=max(Decimal("0"), _independent_depth),
        volatility_bps=Decimal(str(max(0.0, max_move * 100))),
        churn_score=int(market_confidence.manipulation_score),
        network_fee_xch=Decimal(str(max(0.0, _smart_fee_xch))),
        expected_cancel_requotes=int(getattr(cfg, "EXPECTED_CANCEL_REQUOTES", 2) or 0),
        minimum_profit_xch=Decimal(
            str(getattr(cfg, "MINIMUM_PROFIT_XCH", Decimal("0.0001")))
        ),
    )
    _depth_refusal, _depth_warning = _independent_depth_decision(
        _offer_book_policy,
        thin_market_mode=thin_market_mode,
        market_confidence_state=market_confidence.state,
    )
    if _depth_refusal is not None:
        return jsonify(_depth_refusal), 409
    if _depth_warning:
        messages.append(_depth_warning)
    _policy_spread_bps = Decimal(_offer_book_policy["recommended_spread_bps"])
    _pre_policy_spread_bps = base_spread_bps
    _pre_policy_edge_bps = inner_edge_bps
    if _policy_spread_bps > Decimal(str(base_spread_bps)):
        base_spread_bps = float(_policy_spread_bps)
        inner_edge_bps = max(100, int(base_spread_bps * 0.4))
        required_outer_bps = (inner_edge_bps * 3 + 1) // 2
        min_spread_bps = max(200, int(base_spread_bps * 0.6), required_outer_bps)
        max_spread_bps = max(min_spread_bps * 2, min(int(base_spread_bps * 2), 1500))
        exact_policy_spread = Decimal(str(base_spread_bps))
        requote_bps = max(
            Decimal("150"),
            min(
                exact_policy_spread * Decimal("0.80"),
                max(
                    exact_policy_spread * Decimal("0.55"),
                    Decimal(str(requote_bps)),
                ),
            ),
        )

    # The sell sizes above were fitted to the CAT budget at the spread that
    # stood before the offer-book policy. A wider final spread prices every
    # sell slot higher, so the same XCH sizes would prepare far less CAT and
    # strand the rest in the topup coin (issue #299). Refit them so the
    # final ladder deploys the CAT that was planned.
    if (
        base_spread_bps > _pre_policy_spread_bps
        and liquidity_mode != "buy_only"
        and _avail_cat > 0
        and mid_price
        and mid_price > 0
        and _smart_sell_inner > 0
    ):
        _refit_hm = 1.0 + (coin_prep_headroom_pct / 100.0)
        _refit_sniper_cat = (
            round((_smart_sniper_size / mid_price) * _refit_hm) * _smart_sniper_prep
            if _smart_sniper_size > 0
            else 0
        )
        _refit_budget_cat = max(
            0.0, _avail_cat - _refit_sniper_cat - round(_topup_buffer_cat)
        )
        _refit_sizes, _refit_old_cat, _refit_new_cat = _refit_sell_sizes_for_spread(
            mid_price=mid_price_decimal,
            old_spread_bps=_pre_policy_spread_bps,
            old_edge_bps=_pre_policy_edge_bps,
            new_spread_bps=base_spread_bps,
            new_edge_bps=inner_edge_bps,
            max_sell=_smart_max_sell,
            tier_counts={
                "inner": _sell_n_inner,
                "mid": _sell_n_mid,
                "outer": _sell_n_outer,
                "extreme": _sell_n_extreme,
            },
            tier_spares={
                "inner": _sell_spare_inner,
                "mid": _sell_spare_mid,
                "outer": _sell_spare_outer,
                "extreme": _sell_spare_extreme,
            },
            tier_sizes_xch={
                "inner": _smart_sell_inner,
                "mid": _smart_sell_mid,
                "outer": _smart_sell_outer,
                "extreme": _smart_sell_extreme,
            },
            headroom_mult=_refit_hm,
            cat_budget=_refit_budget_cat,
            min_offer_xch=_MIN_OFFER_XCH,
        )
        if _refit_sizes["inner"] != Decimal(str(_smart_sell_inner)):
            _refit_old_inner = _smart_sell_inner
            # The surrounding Smart Settings pipeline still carries sizes as
            # 4dp floats; the helper's Decimal sizes are already quantized.
            _smart_sell_inner = float(_refit_sizes["inner"])
            _smart_sell_mid = float(_refit_sizes["mid"])
            _smart_sell_outer = float(_refit_sizes["outer"])
            _smart_sell_extreme = float(_refit_sizes["extreme"])
            # Keep shared sizes in sync (pre-F62 callers read these)
            _smart_inner = _smart_sell_inner
            _smart_mid = _smart_sell_mid
            _smart_outer = _smart_sell_outer
            _smart_extreme = _smart_sell_extreme
            messages.append(
                f"Sell sizes refitted to the final {base_spread_bps / 100:.1f}% "
                f"spread: inner {_refit_old_inner:.4f} → {_smart_sell_inner:.4f} XCH, "
                f"~{_refit_new_cat:,.0f} CAT prepared (planned {_refit_old_cat:,.0f})"
            )
            slog(
                "smart_defaults",
                "Sell sizes refitted for the final spread",
                {
                    "spread_bps_before": _pre_policy_spread_bps,
                    "spread_bps_after": base_spread_bps,
                    "inner_size_xch_before": _refit_old_inner,
                    "inner_size_xch_after": _smart_sell_inner,
                    "cat_prepared": _refit_new_cat,
                    "cat_planned": _refit_old_cat,
                },
            )

    _dbx_cap_status = _dbx_cap_outcome(
        pair_incentivized=_dbx_defaults.get("pair_incentivized"),
        cap_bps=int(_dbx_defaults.get("dbx_max_spread_bps") or 0),
        required_spread_bps=Decimal(str(base_spread_bps)),
        requested=dbx_cap,
    )
    if _dbx_cap_status["dbx_cap_applied"]:
        messages.append(
            "DBX cap applied: the final safe spread remains inside Dexie's "
            f"{Decimal(str(_dbx_defaults['dbx_max_spread_bps'])) / Decimal('100'):.1f}% "
            "reward cap"
        )
    elif dbx_cap and _dbx_cap_status["dbx_cap_blocked_reason"]:
        messages.append(
            "DBX cap not applied: "
            f"{_dbx_cap_status['dbx_cap_blocked_reason']} Safety takes priority "
            "over incentive eligibility."
        )

    _toxicity_defaults = _smart_toxicity_defaults(
        avail_xch=_avail_xch,
        avail_cat=_avail_cat,
        liquidity_mode=liquidity_mode,
        risk_level=risk_level,
        activity_level=activity_level,
        fills_per_day=fills_per_day,
        daily_volume=daily_volume,
        regime=regime,
        arb_gap_bps=arb_gap_bps,
        orderbook=orderbook,
    )
    messages.append(
        "Adverse-selection guard: "
        f"{_toxicity_defaults['toxicity_protection_level']} protection"
    )

    _smart_trade_bound_candidates = [
        _smart_trade_size,
        _smart_inner,
        _smart_mid,
        _smart_outer,
        _smart_extreme,
        _smart_buy_inner,
        _smart_buy_mid,
        _smart_buy_outer,
        _smart_buy_extreme,
        _smart_sell_inner,
        _smart_sell_mid,
        _smart_sell_outer,
        _smart_sell_extreme,
    ]
    _smart_max_trade_xch = round(
        max(
            (float(v) for v in _smart_trade_bound_candidates if float(v or 0) > 0),
            default=0.0,
        ),
        4,
    )

    result = {
        "market_model": "offer_book",
        "market_risk_preset": _risk_profile_name,
        "market_confidence": market_confidence.state,
        "market_data_valid": market_confidence.data_valid,
        "market_provider_redundancy": market_confidence.provider_redundancy,
        "market_follow_capacity_fraction": str(
            market_confidence.follow_capacity_fraction
        ),
        "market_stage": market_confidence.market_stage,
        "market_confidence_reason_codes": list(market_confidence.reason_codes),
        "market_evidence_digests": list(market_confidence.evidence_digests),
        "market_source_health": dict(market_confidence.source_health),
        "market_trusted_bid": market_confidence.trusted_bid,
        "market_trusted_ask": market_confidence.trusted_ask,
        "market_trusted_midpoint": market_confidence.trusted_midpoint,
        "market_independent_bid_depth_xch": orderbook["buy_depth_xch"],
        "market_independent_ask_depth_xch": orderbook["sell_depth_xch"],
        "offer_book_policy": _offer_book_policy,
        "minimum_profit_xch": str(
            getattr(cfg, "MINIMUM_PROFIT_XCH", Decimal("0.0001"))
        ),
        "expected_cancel_requotes": int(
            getattr(cfg, "EXPECTED_CANCEL_REQUOTES", 2) or 0
        ),
        "competition_cooldown_secs": int(
            getattr(cfg, "COMPETITION_COOLDOWN_SECS", 30) or 30
        ),
        "tibet_status": "retired",
        # Smart Pricing
        "dynamic_spread_enabled": bool(
            orderbook.get("best_bid", 0) > 0 and orderbook.get("best_ask", 0) > 0
        ),
        "base_spread_bps": int(round(base_spread_bps)),
        "volatility_window_hours": volatility_window,
        "min_edge_bps": int(round(inner_edge_bps)),  # env key is MIN_EDGE_BPS
        "min_spread_bps": int(round(min_spread_bps)),
        "max_spread_bps": int(round(max_spread_bps)),
        "market_toxicity_enabled": _toxicity_defaults["market_toxicity_enabled"],
        "toxicity_protection_level": _toxicity_defaults["toxicity_protection_level"],
        "toxicity_widen_start": _toxicity_defaults["toxicity_widen_start"],
        "toxicity_elevated_start": _toxicity_defaults["toxicity_elevated_start"],
        "toxicity_throttle_start": _toxicity_defaults["toxicity_throttle_start"],
        "toxicity_cancel_start": _toxicity_defaults["toxicity_cancel_start"],
        "toxicity_throttle_secs": _toxicity_defaults["toxicity_throttle_secs"],
        "toxicity_decay_per_loop": _toxicity_defaults["toxicity_decay_per_loop"],
        "toxicity_max_spread_multiplier": _toxicity_defaults[
            "toxicity_max_spread_multiplier"
        ],
        "toxicity_min_throttle_signals": _toxicity_defaults[
            "toxicity_min_throttle_signals"
        ],
        "toxicity_cancel_enabled": _toxicity_defaults["toxicity_cancel_enabled"],
        "inventory_enabled": True,
        "skew_intensity": skew_intensity,
        "max_position_xch": max_position,
        "spread_bps": int(round(base_spread_bps)),
        "loop_seconds": loop_seconds,
        # Auto-Requote
        "auto_requote": True,
        "requote_bps": int(round(requote_bps)),
        # F82 (2026-04-20): requote cooldown derived from fill frequency
        # + volatility + risk profile (was hardcoded 60s).
        # Base anchors on fill rate — busy markets need faster refresh
        # (30s), quiet markets avoid churn (90s). Volatile regimes widen
        # 25% so offers ride through noise. spread_step_mult applies the
        # risk bias (conservative +20% cooldown = less churn, aggressive
        # -15% = chase price). Clamped 20–180s.
        "requote_cooldown": max(
            20,
            min(
                180,
                int(
                    round(
                        (
                            30
                            if fills_per_day > 10
                            else 45
                            if fills_per_day > 3
                            else 60
                            if fills_per_day > 1
                            else 90
                        )
                        * (1.25 if regime in ("extreme", "volatile") else 1.0)
                        * _rp["spread_step_mult"]
                    )
                ),
            ),
        ),
        "requote_batch_size": requote_batch_size,
        # Safety & Limits (reserves intentionally excluded — user's choice)
        "max_mid_move": round(max_mid_move, 1),
        "dynamic_limit_pct": dynamic_limit_pct,
        "max_step_change_pct": max_step_change_pct,
        "tibet_shock_cancel_trigger_pct": tibet_shock_cancel_trigger_pct,
        "arb_alert_threshold_bps": int(
            round(arb_alert_threshold_bps)
        ),  # env key is ARB_ALERT_THRESHOLD_BPS
        "min_mid": min_mid,
        "max_mid": max_mid,
        # Market Intelligence — pulled from Dexie's live /v1/incentives feed
        # so the spread cap and pair_incentivized flag reflect what Dexie
        # actually publishes today, not the (broken) ticker-field check or a
        # hard-coded 5%.
        "competitor_aware_enabled": competitor_enabled,
        **_dbx_defaults,
        **_dbx_cap_status,
        # Coin Prep (all market-derived)
        "coin_prep_multiplier": coin_prep_multiplier,
        "coin_prep_headroom_pct": coin_prep_headroom_pct,
        "inner_tier_spare_count": _spare_inner,
        "mid_tier_spare_count": _spare_mid,
        "outer_tier_spare_count": _spare_outer,
        "extreme_tier_spare_count": _spare_extreme,
        # Per-side spares (V4): buy side uses the reversed values when
        # BUY_LADDER_REVERSED is on so the frontend swap → launcher flip chain
        # places the densest spare pool at the smallest coin SIZE (which under
        # reverse-buy lives at the most-active slot inner). Sell side keeps
        # the standard size-indexed spares (largest spare on largest size, since
        # sell slot inner = inner SIZE).
        "buy_inner_tier_spare_count": _buy_spare_inner,
        "buy_mid_tier_spare_count": _buy_spare_mid,
        "buy_outer_tier_spare_count": _buy_spare_outer,
        "buy_extreme_tier_spare_count": _buy_spare_extreme,
        "sell_inner_tier_spare_count": _sell_spare_inner,
        "sell_mid_tier_spare_count": _sell_spare_mid,
        "sell_outer_tier_spare_count": _sell_spare_outer,
        "sell_extreme_tier_spare_count": _sell_spare_extreme,
        # F65 (2026-04-12): snapshot the mid_price used by Smart Settings
        # so the frontend coin-prep preview uses the SAME price for
        # per-coin token calculations — not the live price which may
        # have drifted since Smart Settings ran, causing false
        # overshoot warnings.
        "smart_mid_price": mid_price if mid_price and mid_price > 0 else None,
        # Transaction Fees (Coinset-estimated or existing values)
        "transaction_fee_mode": "auto",
        "transaction_fee_xch": _smart_fee_xch,
        "fee_coin_size_xch": _fee_coin_size,
        "fee_prep_count": _fee_prep_count,
        # F82 (2026-04-20): target confirmation window drives the runtime
        # fee estimator in ``tx_fees.py``. Risk-profile scaled:
        # conservative=300s (cheapest), balanced=120s, aggressive=60s
        # (fastest).
        "transaction_fee_target_secs": _fee_target_secs,
        # F49 (2026-04-09): two-tier reserve — topup pool allocation
        # F55 (2026-04-09): use the FINAL adjusted `_topup_buffer_xch`
        # rather than the raw 10%-of-bottleneck value. The two diverged
        # whenever CAT was the bottleneck or the 2× largest-tier floor
        # bumped the buffer up — leaving the GUI form input showing
        # one number while the log message reported a different one.
        #
        # `xch_reserve` / `cat_reserve` above are the user's untouchable
        # hard floor (set in step 1 of settings). The topup pool is the
        # working allocation Smart Settings carves out of the remaining
        # balance for the coin-splitting worker to consume. After all
        # adjustments it equals (avail − fees − sniper − trading), which
        # captures both the original 10% slice AND any XCH stranded by
        # a CAT-side bottleneck.
        #
        # The frontend writes these to .env on save; `cfg.update()`
        # clears the session spend counter whenever either value
        # changes, so a fresh Smart Settings run always gets a fresh
        # budget.
        "topup_pool_pct": _TOPUP_BUFFER_PCT,
        "topup_pool_xch": round(_topup_buffer_xch, 4) if _topup_buffer_xch > 0 else 0,
        # CAT side: per-side computation, capped by the final F65 verifier
        # when sniper/topup/tier prep would otherwise exceed the balance.
        "topup_pool_cat": _topup_buffer_cat if _topup_buffer_cat > 0 else 0,
        # Ladder Strategy
        # Reversed (True) is the recommended default. Under reverse-buy the
        # buy ladder is asymmetric to the sell ladder:
        #   * Sell side (unchanged):  inner = LARGE, extreme = small
        #     (big sells nearest mid where buyers cluster)
        #   * Buy side (reversed):    inner = small, extreme = LARGE
        #     (small commits near mid, big commits only trigger on a deep drop)
        # So toggle ON = reverse-on = "buy: small near price → large far",
        # matching the tooltip on the GUI checkbox.
        #
        # The concrete Smart Defaults code lives around line 8645:
        #   _smart_buy_inner   = base × _size_mults[3]  # smallest mult → smallest size
        #   _smart_buy_extreme = base × _size_mults[0]  # biggest mult  → biggest size
        #
        # F78 (fix history): this field was hardcoded to False here, which
        # overrode the recommendation every time Smart Settings ran. Now
        # returns True so the recommended layout actually gets applied.
        # User can still override via the GUI toggle after Smart Settings.
        "buy_ladder_reversed": True,
        # Offer Sizing (capital-derived — requires reserve params from frontend step 1)
        "max_active_buy": _smart_max_buy,
        "max_active_sell": _smart_max_sell,
        "default_trade_xch": round(_smart_trade_size, 4)
        if _smart_trade_size > 0
        else None,
        "min_trade_xch": round(_MIN_OFFER_XCH, 4),
        "max_trade_xch": _smart_max_trade_xch if _smart_max_trade_xch > 0 else None,
        # Legacy single-shared size fields (kept in sync with the SELL
        # side so pre-F62 callers continue to work).
        "inner_size_xch": _smart_inner if _smart_inner > 0 else None,
        "mid_size_xch": _smart_mid if _smart_mid > 0 else None,
        "outer_size_xch": _smart_outer if _smart_outer > 0 else None,
        "extreme_size_xch": _smart_extreme if _smart_extreme > 0 else None,
        # F62 (2026-04-09): per-side tier sizes. Position-semantic on both
        # sides — BUY_INNER_SIZE_XCH is what position inner buys spend,
        # SELL_INNER_SIZE_XCH is what position inner sells spend. Under
        # reverse-buy, the BUY values are naturally smaller at position
        # inner (tight side) and larger at position extreme (wide side)
        # because Smart Settings computes them directly from the XCH
        # budget without any shared solver constraint.
        "buy_inner_size_xch": _smart_buy_inner if _smart_buy_inner > 0 else None,
        "buy_mid_size_xch": _smart_buy_mid if _smart_buy_mid > 0 else None,
        "buy_outer_size_xch": _smart_buy_outer if _smart_buy_outer > 0 else None,
        "buy_extreme_size_xch": _smart_buy_extreme if _smart_buy_extreme > 0 else None,
        "sell_inner_size_xch": _smart_sell_inner if _smart_sell_inner > 0 else None,
        "sell_mid_size_xch": _smart_sell_mid if _smart_sell_mid > 0 else None,
        "sell_outer_size_xch": _smart_sell_outer if _smart_sell_outer > 0 else None,
        "sell_extreme_size_xch": _smart_sell_extreme
        if _smart_sell_extreme > 0
        else None,
        "inner_tier_count": _smart_n_inner if _smart_n_inner > 0 else None,
        "mid_tier_count": _smart_n_mid if _smart_n_mid > 0 else None,
        "outer_tier_count": _smart_n_outer if _smart_n_outer >= 0 else None,
        "extreme_tier_count": _smart_n_extreme if _smart_n_extreme >= 0 else None,
        # Per-side live counts (V4): buy side uses the reversed values when
        # BUY_LADDER_REVERSED is on so the densest count lands at the smallest
        # coin SIZE (slot inner under reverse-buy). The frontend then performs
        # its inner↔extreme swap to convert these size-indexed values into
        # position-indexed BUY_*_TIER_COUNT inputs.
        "buy_inner_tier_count": _buy_n_inner if _buy_n_inner > 0 else None,
        "buy_mid_tier_count": _buy_n_mid if _buy_n_mid > 0 else None,
        "buy_outer_tier_count": _buy_n_outer if _buy_n_outer >= 0 else None,
        "buy_extreme_tier_count": _buy_n_extreme if _buy_n_extreme >= 0 else None,
        "sell_inner_tier_count": _sell_n_inner if _sell_n_inner > 0 else None,
        "sell_mid_tier_count": _sell_n_mid if _sell_n_mid > 0 else None,
        "sell_outer_tier_count": _sell_n_outer if _sell_n_outer >= 0 else None,
        "sell_extreme_tier_count": _sell_n_extreme if _sell_n_extreme >= 0 else None,
        "_capital_plan": _capital_plan,
        # Bot Operations
        # Smart Settings sizes a sniper pool (_smart_sniper_size /
        # _smart_sniper_prep are carved BEFORE _trading_xch, so the pool
        # always fits within the wallet). Previously this field was
        # `getattr(cfg, "SNIPER_ENABLED", True)` — a pass-through from the
        # current config. If the user had ever toggled sniper off, Smart
        # Settings kept emitting sniper_enabled=False even while still
        # allocating the pool sizing, so the GUI preview hid the row and
        # coin prep never built the tier. Auto-enable whenever there's a
        # real pool to prepare (two_sided mode, size>0, count>0); single-
        # sided modes leave it off (sniper needs both sides). Users can
        # still uncheck the box after Smart Settings runs if they want it
        # off — a subsequent Smart Settings click will re-enable it, but
        # that's the point of Smart Settings. `_sniper_auto` is computed
        # just above the `result = {…}` dict literal (see a few lines up).
        "sniper_enabled": bool(_sniper_auto),
        "sniper_size_xch": _smart_sniper_size,
        "sniper_prep_count": _smart_sniper_prep,
        # F82 (2026-04-20): derive re-arm thresholds from the same market
        # signals that drive the main requote step — stops Smart Settings
        # passing through a bad .env value (e.g. 0%, which makes sniper
        # re-arm on every price tick → review-settings warning & thrash).
        #
        # Price-move trigger: how far the mid must move before the previous
        # probe's pricing is stale. Anchor at 40% of base_spread — smaller
        # than the main requote (60%) because sniper probes are
        # expendable and benefit from faster refresh.
        #
        # Gap-move trigger: how far the dex/tibet arb gap must shift
        # before the edge is worth re-probing. Anchor at 50% of
        # arb_alert_threshold so re-arm fires at roughly half the
        # alert-worthy gap.
        #
        # Volatility widen + spread_step_mult are reused from the requote
        # logic so conservative/balanced/aggressive behave consistently
        # across all three step-size knobs. Clamped to 50–500 bps
        # (0.5%–5%): floor stops the 0% bug, ceiling keeps probes
        # responsive on thin-liquidity tokens.
        "sniper_rearm_price_move_bps": int(
            round(
                max(
                    50,
                    min(
                        500,
                        base_spread_bps
                        * 0.40
                        * (1.15 if regime in ("extreme", "volatile") else 1.0)
                        * _rp["spread_step_mult"],
                    ),
                )
            )
        ),
        "sniper_rearm_gap_move_bps": int(
            round(
                max(
                    50,
                    min(
                        500,
                        arb_alert_threshold_bps
                        * 0.50
                        * (1.15 if regime in ("extreme", "volatile") else 1.0)
                        * _rp["spread_step_mult"],
                    ),
                )
            )
        ),
        "splash_enabled": cfg.SPLASH_ENABLED,
        "enable_coin_prep": cfg.ENABLE_COIN_PREP,
        "enable_runtime_coin_health": cfg.ENABLE_RUNTIME_COIN_HEALTH,
        # F78: expose the risk-profile multipliers that shaped this
        # response. Lets the operator see exactly what `conservative` /
        # `balanced` / `aggressive` actually changed vs each other,
        # rather than guessing from output diffs. Filled below the result
        # construction so it captures any mid-flight overrides.
        "_risk_profile_meta": {
            "name": _risk_profile_name,
            "multipliers": dict(_rp),
        },
        # V2 Metadata for toast + GUI
        "_data_sources": {
            "version": 2,
            "asset_id": asset_id,
            "cat_wallet_id": cat_wid,
            "cat_decimals": decimals,
            "cat_ticker_id": ticker_id,
            "cat_name": cat_name,
            "risk_profile": _risk_profile_name,
            "has_wallet_balance": has_wallet,
            "has_both_prices": has_both_prices,
            "has_trade_history": bool(trades),
            "has_competitor_data": orderbook["has_data"],
            "has_tibet_pool": False,
            "has_tibet_quote": False,
            "tibet_status": "retired",
            "has_spacescan": spacescan.get("has_data", False),
            "has_bot_history": bot_perf.get("has_history", False),
            "mid_price": mid_price,
            "arb_gap_bps": round(arb_gap_bps, 1),
            "pool_depth_xch": pool_xch,
            "competitor_spread_bps": round(
                orderbook.get("competitor_spread_bps", 0), 0
            ),
            # F76: return full precision (was rounding to 2dp, which caused a
            # systematic over-report — 110.6773 → 110.68 — that bled into
            # the GUI's F66 residual-filler and tripped its own preflight).
            # Truncate rather than round so we NEVER over-report the balance.
            "xch_balance": int(float(xch_spendable) * 10000) / 10000,
            "data_quality_score": quality_score,
            "data_quality_label": quality_label,
            "volatility_regime": regime,
            "liquidity_level": liq.get("level", "unknown"),
            "fills_per_day": fills_per_day,
            "volume_trend": trades.get("volume_trend", "unknown")
            if trades
            else "unknown",
            "risk_level": risk_level,
            "messages": messages,
        },
        # V2: Full analysis available for GUI expansion
        "_analysis": {
            "volatility": vol,
            "liquidity": liq,
            "token_health": health,
            "bot_performance": bot_perf,
            "data_quality": quality,
        },
    }

    print(
        f"[SMART_DEFAULTS v2] Offers: buy={_smart_max_buy}, sell={_smart_max_sell} | "
        f"Tiers: inner={_smart_inner}, mid={_smart_mid}, outer={_smart_outer}, extreme={_smart_extreme} | "
        + (
            f"Sell tiers: {_sell_n_inner}/{_sell_n_mid}/{_sell_n_outer}/{_sell_n_extreme} | "
            if _sell_n_inner != _smart_n_inner
            else ""
        )
        + f"Spares: inner={_spare_inner}, mid={_spare_mid}, outer={_spare_outer}, extreme={_spare_extreme} | "
        f"Position: {max_position} XCH | Skew: {skew_intensity}"
    )
    print(
        f"[SMART_DEFAULTS v2] === Done! Spread: {api_server._bps_to_pct(base_spread_bps)}, "
        f"Requote: {api_server._bps_to_pct(requote_bps)}, "
        f"Quality: {quality_score}% ===\n"
    )
    log_event(
        "success",
        "smart_defaults",
        f"Smart Settings: Spread {api_server._bps_to_pct(base_spread_bps)}, "
        f"Requote {api_server._bps_to_pct(requote_bps)}, "
        f"Quality {quality_score}% ({quality_label})",
        {
            "version": 2,
            "base_spread_bps": base_spread_bps,
            "requote_bps": requote_bps,
            "quality_score": quality_score,
            "regime": regime,
            "fills_per_day": fills_per_day,
            "mid_price": mid_price,
            "arb_gap_bps": round(arb_gap_bps, 1),
        },
    )

    # ── LIQUIDITY MODE POST-PROCESS ──────────────────────────────────────
    # The capital-plan solver sizes the active side. When the caller pinned a
    # single side via `liquidity_mode`, scrub the
    # disabled side's fields so the save layer writes a clean config
    # without stale SELL_* or BUY_* residue.
    #
    # Buy-only: zero MAX_ACTIVE_SELL, null out sell_*_size_xch and all
    # sell-side tier counts / spares. Keep buy_* intact. Sniper off
    # (arb needs both sides). Reverse-buy respected.
    #
    # Sell-only: mirror — zero buy side, keep sell. Sniper off.
    # Reverse-buy flag becomes a no-op (no buy ladder to reverse).
    result["liquidity_mode"] = liquidity_mode
    if liquidity_mode == "buy_only":
        _zero_fields = [
            "max_active_sell",
            "sell_inner_size_xch",
            "sell_mid_size_xch",
            "sell_outer_size_xch",
            "sell_extreme_size_xch",
            "sell_inner_tier_count",
            "sell_mid_tier_count",
            "sell_outer_tier_count",
            "sell_extreme_tier_count",
            "sell_inner_tier_spare_count",
            "sell_mid_tier_spare_count",
            "sell_outer_tier_spare_count",
            "sell_extreme_tier_spare_count",
            # Topup and reserve CAT are the token side — in buy-only
            # we DO still keep CAT reserve (it protects any existing
            # CAT balance from being treated as spendable) but the
            # bot-side topup CAT pool is meaningless.
            "topup_pool_cat",
        ]
        for k in _zero_fields:
            result[k] = 0 if k in ("max_active_sell", "topup_pool_cat") else None
        # Ensure max_position_xch covers the full buy ladder so the position
        # guard (offer_manager: hard limit = max_position * 1.1) never blocks
        # initial ladder creation. Use /0.9 for headroom; round up to 1 dp.
        _buy_ladder_xch = sum(
            (result.get(f"buy_{_t}_size_xch") or 0)
            * (result.get(f"buy_{_t}_tier_count") or 0)
            for _t in ("inner", "mid", "outer", "extreme")
        )
        if _buy_ladder_xch > 0:
            import math as _math_mp

            _min_pos = round(_math_mp.ceil(_buy_ladder_xch / 0.9 * 10) / 10, 1)
            if (result.get("max_position_xch") or 0) < _min_pos:
                result["max_position_xch"] = _min_pos
        # Sniper arb needs both sides
        result["sniper_enabled"] = False
        result["sniper_prep_count"] = 0
        result["inventory_enabled"] = False
        result["messages"] = (result.get("messages") or []) + [
            "Buy-only mode: sell ladder disabled; sniper and inventory skew are two-sided only."
        ]
        print("[SMART_DEFAULTS] liquidity_mode=buy_only — zeroed sell-side fields")
    elif liquidity_mode == "sell_only":
        _zero_fields = [
            "max_active_buy",
            "buy_inner_size_xch",
            "buy_mid_size_xch",
            "buy_outer_size_xch",
            "buy_extreme_size_xch",
            "buy_inner_tier_count",
            "buy_mid_tier_count",
            "buy_outer_tier_count",
            "buy_extreme_tier_count",
            "buy_inner_tier_spare_count",
            "buy_mid_tier_spare_count",
            "buy_outer_tier_spare_count",
            "buy_extreme_tier_spare_count",
            "topup_pool_xch",
        ]
        for k in _zero_fields:
            result[k] = 0 if k in ("max_active_buy", "topup_pool_xch") else None
        # Reverse-buy is a buy-ladder concept — force off in sell-only.
        result["buy_ladder_reversed"] = False
        # Ensure max_position_xch covers the full sell ladder so the position
        # guard (offer_manager: hard limit = max_position * 1.1) never blocks
        # initial ladder creation. Use /0.9 for headroom; round up to 1 dp.
        _sell_ladder_xch = sum(
            (result.get(f"sell_{_t}_size_xch") or 0)
            * (result.get(f"sell_{_t}_tier_count") or 0)
            for _t in ("inner", "mid", "outer", "extreme")
        )
        if _sell_ladder_xch > 0:
            import math as _math_mp

            _min_pos = round(_math_mp.ceil(_sell_ladder_xch / 0.9 * 10) / 10, 1)
            if (result.get("max_position_xch") or 0) < _min_pos:
                result["max_position_xch"] = _min_pos
        # Sniper arb needs both sides
        result["sniper_enabled"] = False
        result["sniper_prep_count"] = 0
        result["inventory_enabled"] = False
        result["messages"] = (result.get("messages") or []) + [
            "Sell-only mode: buy ladder disabled; sniper and inventory skew are two-sided only."
        ]
        print("[SMART_DEFAULTS] liquidity_mode=sell_only — zeroed buy-side fields")

    _position_limit = _chosen_position_limit(position_limit_xch)
    result["position_limit_chosen"] = _position_limit is not None
    _limit_refusal = _put_balance_on_offer(
        result,
        messages,
        asset_id=asset_id,
        mid_price=mid_price_decimal,
        cat_decimals=int(decimals),
        available={
            "buy": Decimal(str(_avail_xch)),
            "sell": Decimal(str(_avail_cat)),
        },
        fees_xch=Decimal(str(_fee_pool_xch)),
        reserve_pct=_keep_in_reserve_pct(keep_in_reserve_pct),
        limit_xch=_position_limit,
        min_offer_xch=Decimal(str(_MIN_OFFER_XCH)),
    )
    if _limit_refusal is not None:
        return jsonify(_limit_refusal), 409
    _asked_offers = int(target_offers or 0)
    for _side in ("buy", "sell"):
        _got = int(result.get(f"max_active_{_side}") or 0)
        if 0 < _got < _asked_offers:
            messages.append(
                f"The plan has {_got} {_side} offers, fewer than the {_asked_offers} "
                "you asked for, usually because one side of your wallet cannot fund "
                "more. Each one is larger as a result, so check the sizes before "
                "starting."
            )
    if _position_limit is not None:
        # The operator chose how much they are willing to hold. The ladders
        # were sized to fit it, so it is never raised for them.
        result["max_position_xch"] = float(_position_limit)
        return jsonify(result)

    # ── UNIVERSAL MAX_POSITION_XCH CONSISTENCY CLAMP ──────────────────────
    # The position hard guard in offer_manager.create_ladder() refuses to
    # create a ladder whose projected XCH exposure would exceed
    # MAX_POSITION_XCH × 1.1. Smart Defaults derives MAX_POSITION_XCH from
    # wallet-size percentages (risk_level × position_mult) while the ladder
    # is sized independently from the trading budget — those two can
    # disagree, and when they do the bot blocks its own first cycle with
    # `position_hard_guard_blocked`.
    #
    # Raise MAX_POSITION_XCH to cover the WORST CASE of:
    #   1. buy-side tier-summed ladder value   (all buys fill → long)
    #   2. sell-side tier-summed ladder value  (all sells fill → short)
    #   3. default_trade_xch × max_active_buy  (guard's current naive proxy)
    #   4. default_trade_xch × max_active_sell
    # Dividing by 0.9 gives the 1.1× hard limit ~22% headroom over the
    # ladder worst-case, so ordinary operation stays well clear of the
    # guard. The existing buy_only/sell_only post-process branches apply a
    # similar clamp for single-sided modes; this catches the default
    # both-sides path which previously had no such check.
    try:
        import math as _math_mp

        _buy_ladder_xch = 0.0
        _sell_ladder_xch = 0.0
        for _t in ("inner", "mid", "outer", "extreme"):
            _bs = result.get(f"buy_{_t}_size_xch") or 0
            _bc = result.get(f"buy_{_t}_tier_count") or 0
            _buy_ladder_xch += float(_bs) * float(_bc)
            _ss = result.get(f"sell_{_t}_size_xch") or 0
            _sc = result.get(f"sell_{_t}_tier_count") or 0
            _sell_ladder_xch += float(_ss) * float(_sc)
        _dts = float(result.get("default_trade_xch") or 0)
        _mab = float(result.get("max_active_buy") or 0)
        _mas = float(result.get("max_active_sell") or 0)
        _worst = max(_buy_ladder_xch, _sell_ladder_xch, _dts * _mab, _dts * _mas)
        if _worst > 0:
            _min_pos = round(_math_mp.ceil(_worst / 0.9 * 10) / 10, 1)
            _cur = float(result.get("max_position_xch") or 0)
            if _cur < _min_pos:
                result["max_position_xch"] = _min_pos
                result.setdefault("messages", []).append(
                    f"MAX_POSITION_XCH raised {_cur} → {_min_pos} XCH so the "
                    f"position guard's 1.1× hard limit covers the full "
                    f"ladder (worst-case fill = {_worst:.2f} XCH)."
                )
                print(
                    f"[SMART_DEFAULTS] Max position consistency clamp: "
                    f"{_cur} → {_min_pos} XCH "
                    f"(worst-case ladder {_worst:.2f} XCH, "
                    f"buy={_buy_ladder_xch:.2f} sell={_sell_ladder_xch:.2f} "
                    f"guard_buy={_dts * _mab:.2f} guard_sell={_dts * _mas:.2f})"
                )
    except Exception as _mp_err:
        print(f"[SMART_DEFAULTS] Max position consistency clamp skipped: {_mp_err}")

    return jsonify(result)
