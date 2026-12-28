"""The one market price and padding every coin size is worked out from.

Coin Prep, top-ups, the coin classifier, the size-drift check and the fee
quote each turn "XCH per offer" into "tokens per coin". They must agree, or
good coins are re-labelled and rebuilt. In a thin market sells are posted from
the outside ask rather than the midpoint, so that is what their coins must be
sized for. The price is recorded when Coin Prep starts and then left alone:
one rival offer appearing or leaving must not change every coin's target.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Optional

import database
from config import cfg
from ladder_sizing import TIER_ORDER, summarize_sell_ladder_cat, thin_market_side_mid

SAVED_PRICE_MAX_AGE = timedelta(minutes=15)


def _positive(value) -> Optional[Decimal]:
    try:
        price = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return price if price.is_finite() and price > 0 else None


def _key(asset_id: str) -> str:
    return f"sell_sizing_mid:{str(asset_id or '').strip().lower()}"


def prep_headroom_pct(side: str) -> Decimal:
    """Padding on prepared coins. Buys have their own once it is set."""
    pct = getattr(cfg, "COIN_PREP_BUY_HEADROOM_PCT", None) if side == "buy" else None
    if pct is None:
        pct = getattr(cfg, "COIN_PREP_HEADROOM_PCT", None)
    try:
        pct = Decimal("10") if pct is None else Decimal(str(pct))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("10")
    return max(Decimal("0"), pct) if pct.is_finite() else Decimal("10")


def current_sell_sizing_mid(asset_id: str, mid) -> Optional[Decimal]:
    """The midpoint whose sell ladder starts where sells are posted now.

    Falls back to ``mid`` outside thin-market mode, and when no outside bid
    and ask were trusted and saved within the last few minutes.
    """
    fallback = _positive(mid)
    if not bool(getattr(cfg, "THIN_MARKET_MODE", False)):
        return fallback
    try:
        saved = database.get_latest_market_confidence_snapshot(asset_id)
        if saved is None or saved["state"] not in ("GREEN", "AMBER"):
            return fallback
        age = datetime.now(timezone.utc) - datetime.fromisoformat(saved["derived_at"])
        if not timedelta(0) <= age <= SAVED_PRICE_MAX_AGE:
            return fallback
        price = thin_market_side_mid(
            "sell",
            trusted_bid=saved["trusted_bid"],
            trusted_ask=saved["trusted_ask"],
            step_bps=getattr(cfg, "THIN_MARKET_EDGE_STEP_BPS", Decimal("10")),
            min_edge_bps=getattr(cfg, "MIN_EDGE_BPS", Decimal("0")),
        )
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return fallback
    return _positive(price) or fallback


def sell_sizing_mid_for_page(asset_id: str) -> Optional[str]:
    """What the page sizes sell coins from, when that is not the midpoint."""
    price = current_sell_sizing_mid(asset_id, None)
    return None if price is None else format(price, "f")


def record_sell_sizing_mid(asset_id: str, price) -> bool:
    value = _positive(price)
    if value is None or not str(asset_id or "").strip():
        return False
    return bool(database.set_setting(_key(asset_id), format(value, "f")))


def recorded_sell_sizing_mid(asset_id: str) -> Optional[Decimal]:
    """The price this token's coins were prepared for, if one was recorded."""
    if not bool(getattr(cfg, "THIN_MARKET_MODE", False)):
        return None
    if not str(asset_id or "").strip():
        return None
    try:
        return _positive(database.get_setting(_key(asset_id)))
    except Exception:
        return None


def sell_sizing_mid_from_sizes(cat_tier_sizes: str) -> Optional[Decimal]:
    """Work back the price from approved coin sizes (``inner=12.3,mid=...``).

    The coins are made at the approved sizes, so the recorded price has to
    match them and not a market that moved after the approval.
    """
    sizes_xch = {
        tier: Decimal(str(getattr(cfg, f"SELL_{tier.upper()}_SIZE_XCH", 0) or 0))
        for tier in TIER_ORDER
    }
    at_one = summarize_sell_ladder_cat(
        mid_price=Decimal("1"),
        spread_fraction=Decimal(str(getattr(cfg, "SPREAD_BPS", 0) or 0)) / 10000,
        max_offers=int(getattr(cfg, "MAX_ACTIVE_SELL_OFFERS", 0) or 0),
        tier_counts={
            tier: int(getattr(cfg, f"SELL_{tier.upper()}_TIER_COUNT", 0) or 0)
            for tier in TIER_ORDER
        },
        tier_sizes_xch=sizes_xch,
        min_edge_bps=Decimal(str(getattr(cfg, "MIN_EDGE_BPS", 0) or 0)),
    ).max_cat_per_tier
    padding = 1 + prep_headroom_pct("sell") / 100
    for entry in str(cat_tier_sizes or "").split(","):
        tier, _, size = entry.partition("=")
        size = _positive(size)
        tokens = at_one.get(tier.strip().lower(), Decimal("0"))
        if size is not None and tokens > 0:
            return _positive(tokens * padding / size)
    return None


def begin_sell_sizing(
    asset_id: str, mid, *, approval_id: Optional[str] = None
) -> Optional[Decimal]:
    """Settle and record the price a starting Coin Prep sizes sell coins at."""
    price = None
    if approval_id and bool(getattr(cfg, "THIN_MARKET_MODE", False)):
        try:
            consent = database.get_coin_prep_fee_approval_context(approval_id)
            binding = json.loads(consent["quote_json"]).get("execution_context") or {}
            price = sell_sizing_mid_from_sizes(
                (binding.get("worker_args") or {}).get("cat_tier_sizes", "")
            )
        except (ArithmeticError, KeyError, TypeError, ValueError):
            price = None
    if price is None:
        price = current_sell_sizing_mid(asset_id, mid)
    if price is not None:
        record_sell_sizing_mid(asset_id, price)
    return price
