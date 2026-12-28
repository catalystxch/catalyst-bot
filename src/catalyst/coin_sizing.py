"""The one market price and padding every coin size is worked out from.

Coin Prep, top-ups, the coin classifier, the size-drift check and the fee
quote each turn "XCH per offer" into "tokens per coin". They must agree, or
good coins are re-labelled and rebuilt. In a thin market sells are posted from
the outside ask rather than the midpoint, so that is what their coins must be
sized for. The price is recorded when Coin Prep finishes and then left alone:
one rival offer appearing or leaving must not change every coin's target.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, Context, Decimal, InvalidOperation
from typing import Optional

import database
from config import cfg
from ladder_sizing import (
    TIER_ORDER,
    classify_slot_tier,
    summarize_sell_ladder_cat,
    ladder_price_for_slot,
    thin_market_edges,
    thin_market_sell_sizing_mid,
    thin_market_slot_price,
)
from super_log import slog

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


def _sell_tier_counts() -> dict:
    return {
        tier: max(0, int(getattr(cfg, f"SELL_{tier.upper()}_TIER_COUNT", 0) or 0))
        for tier in TIER_ORDER
    }


def _max_sell_offers(tier_counts: dict) -> int:
    configured = int(getattr(cfg, "MAX_ACTIVE_SELL_OFFERS", 0) or 0)
    return configured if configured > 0 else sum(tier_counts.values())


def _sell_edge(asset_id: str) -> Optional[Decimal]:
    """The price the first sell is posted at in a thin market, if known.

    None outside thin-market mode, and when no outside bid and ask were
    trusted and saved within the last few minutes.
    """
    if not bool(getattr(cfg, "THIN_MARKET_MODE", False)):
        return None
    try:
        saved = database.get_latest_market_confidence_snapshot(asset_id)
        if saved is None or saved["state"] not in ("GREEN", "AMBER"):
            return None
        age = datetime.now(timezone.utc) - datetime.fromisoformat(saved["derived_at"])
        if not timedelta(0) <= age <= SAVED_PRICE_MAX_AGE:
            return None
        edges = thin_market_edges(
            trusted_bid=saved["trusted_bid"],
            trusted_ask=saved["trusted_ask"],
            step_bps=getattr(cfg, "THIN_MARKET_EDGE_STEP_BPS", Decimal("10")),
        )
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return None
    except sqlite3.Error as exc:
        # The midpoint only makes sell coins a little larger than they need to
        # be. A failed lookup must not take the status page or Coin Prep down.
        slog(
            "COIN_SIZING",
            "Could not read the saved market price; sizing from the midpoint",
            {"error": str(exc)},
            level="warning",
        )
        return None
    return edges[1] if edges else None


def sell_slot_costs(
    asset_id: str, mid, *, tier_counts: dict, spread_bps, min_edge_bps
) -> Optional[dict]:
    """Tokens per XCH of offer, per tier, for a sell ladder being planned.

    Each tier maps to (sum over its slots at the posted prices, tokens its
    coins are sized for), matching how Coin Prep will size them.
    """
    total = sum(tier_counts.values())
    edge = _sell_edge(asset_id)
    depth = getattr(cfg, "THIN_MARKET_LADDER_DEPTH_BPS", Decimal("1000"))
    sizing_mid = _positive(mid)
    if edge is not None:
        sizing_mid = thin_market_sell_sizing_mid(
            edge,
            depth_bps=depth,
            spread_bps=spread_bps,
            min_edge_bps=min_edge_bps,
            max_offers=total,
            tier_counts=tier_counts,
        )
    if not sizing_mid or total <= 0:
        return None
    costs: dict = {}
    for slot in range(total):
        tier = classify_slot_tier(slot, total, tier_counts=tier_counts)
        planned = ladder_price_for_slot(
            slot,
            "sell",
            sizing_mid,
            Decimal(str(spread_bps)) / 10000,
            total,
            min_edge_bps=min_edge_bps,
        )
        posted = (
            planned
            if edge is None
            else thin_market_slot_price(slot, "sell", edge, depth, total)
        )
        if not planned or not posted:
            return None
        live, coin = costs.get(tier, (Decimal("0"), Decimal("0")))
        costs[tier] = (live + 1 / posted, max(coin, 1 / planned))
    return costs


def current_sell_sizing_mid(asset_id: str, mid) -> Optional[Decimal]:
    """The midpoint whose sell ladder fits the prices sells are posted at now.

    Falls back to ``mid`` when ``_sell_edge`` has no price.
    """
    fallback = _positive(mid)
    price = _sell_edge(asset_id)
    if price is None:
        return fallback
    try:
        if bool(getattr(cfg, "TIER_ENABLED", False)):
            tier_counts = _sell_tier_counts()
            price = thin_market_sell_sizing_mid(
                price,
                depth_bps=getattr(cfg, "THIN_MARKET_LADDER_DEPTH_BPS", Decimal("1000")),
                spread_bps=getattr(cfg, "SPREAD_BPS", Decimal("0")),
                min_edge_bps=getattr(cfg, "MIN_EDGE_BPS", Decimal("0")),
                max_offers=_max_sell_offers(tier_counts),
                tier_counts=tier_counts,
            )
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return fallback
    return _positive(price) or fallback


def sell_sizing_for_page(asset_id: str) -> dict:
    """What the page sizes sell coins from. None means the midpoint.

    New coins follow today's prices; coins that already exist are judged by
    the price they were made for. ``sell_price_stale`` means a thin market has
    no recent sell price, as after a restart, so the midpoint is only a guess.
    """

    def _text(price):
        return None if price is None else format(price, "f")

    current = current_sell_sizing_mid(asset_id, None)
    return {
        "sell_sizing_mid": _text(current),
        "sell_price_stale": current is None
        and bool(getattr(cfg, "THIN_MARKET_MODE", False)),
        "prepared_sell_sizing_mid": _text(recorded_sell_sizing_mid(asset_id)),
    }


def record_sell_sizing_mid(asset_id: str, price) -> bool:
    """Remember the price sell coins were just made for. None forgets it."""
    value = None if price is None else _positive(price)
    if not str(asset_id or "").strip() or (value is None and price is not None):
        return False
    text = "" if value is None else format(value, "f")
    return bool(database.set_setting(_key(asset_id), text))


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
    padding = 1 + prep_headroom_pct("sell") / 100
    if not bool(getattr(cfg, "TIER_ENABLED", False)):
        size = _positive(str(cat_tier_sizes or "").partition("=")[2])
        trade = _positive(getattr(cfg, "DEFAULT_TRADE_XCH", 0))
        return trade * padding / size if size and trade else None
    tier_counts = _sell_tier_counts()
    sizes_xch = {
        # Older settings leave these at 0 and use the shared sizes.
        tier: Decimal(
            str(
                getattr(cfg, f"SELL_{tier.upper()}_SIZE_XCH", 0)
                or getattr(cfg, f"{tier.upper()}_SIZE_XCH", 0)
                or 0
            )
        )
        for tier in TIER_ORDER
    }
    at_one = summarize_sell_ladder_cat(
        mid_price=Decimal("1"),
        spread_fraction=Decimal(str(getattr(cfg, "SPREAD_BPS", 0) or 0)) / 10000,
        max_offers=_max_sell_offers(tier_counts),
        tier_counts=tier_counts,
        tier_sizes_xch=sizes_xch,
        min_edge_bps=Decimal(str(getattr(cfg, "MIN_EDGE_BPS", 0) or 0)),
    ).max_cat_per_tier
    # Sizes were rounded up to a whole token unit, so each gives a price at or
    # just below the real one. The highest fits them all; any lower one makes
    # another tier a unit too big, and its new coins are not recognised.
    prices = []
    for entry in str(cat_tier_sizes or "").split(","):
        tier, _, size = entry.partition("=")
        size = _positive(size)
        tokens = at_one.get(tier.strip().lower(), Decimal("0"))
        if size is not None and tokens > 0:
            prices.append(tokens * padding / size)
    if not prices:
        return None
    # Nudged up in the 18th digit so dividing by it cannot spill over a unit.
    return _positive(
        Context(prec=18, rounding=ROUND_CEILING).create_decimal(max(prices))
    )


def starting_sell_sizing_mid(
    asset_id: str, mid, *, approval_id: Optional[str] = None
) -> Optional[Decimal]:
    """The price a starting Coin Prep sizes sell coins at.

    The worker records it once the coins exist, so a run that fails leaves
    the old coins judged by their own price.
    """
    price = None
    if approval_id and bool(getattr(cfg, "THIN_MARKET_MODE", False)):
        try:
            consent = database.get_coin_prep_fee_approval_context(approval_id)
            binding = json.loads(consent["quote_json"]).get("execution_context") or {}
            price = sell_sizing_mid_from_sizes(
                (binding.get("worker_args") or {}).get("cat_tier_sizes", "")
            )
        except (ArithmeticError, KeyError, TypeError, ValueError, sqlite3.Error):
            price = None
    if price is None:
        price = current_sell_sizing_mid(asset_id, mid)
    return price
