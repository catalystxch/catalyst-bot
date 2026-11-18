"""Close the Gap: state, progress and target maths.

A per-asset operator-started campaign that walks the inner thin-market quotes
from the outside book edges towards the trusted mid over a chosen duration.
This module is pure apart from persisting its state as a JSON setting through
``database``; pricing, the bot loop and the API build on it.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Optional, Tuple

import database

STATES = ("off", "running", "paused", "holding")
MAX_DURATION_SECONDS = 30 * 86400
# Longest gap one tick may credit (bot restarts and machine sleep are not progress).
MAX_TICK_GAP_SECONDS = 120

# Held around every read-compare-write of the persisted state (bot loop and
# API), so an operator's start/stop/resume is never overwritten by the loop.
STATE_LOCK = threading.Lock()

_HELD_REASONS = ("holding_last_trusted_price", "using_manual_reference_price")


@dataclass(frozen=True)
class CloseGapState:
    asset_id: str
    state: str = "off"
    duration_seconds: float = 0.0
    active_seconds: float = 0.0
    last_tick_at: Optional[float] = None
    last_fill: Optional[dict] = None
    last_priced: Optional[dict] = None  # {"buy": str|None, "sell": str|None}
    last_requote_at: Optional[dict] = None  # {"buy": float, "sell": float}
    rails: Optional[dict] = None  # {"buy": bool, "sell": bool}
    updated_at: float = 0.0

    def __post_init__(self):
        # Frozen dataclass: fill mutable defaults without sharing instances.
        if self.last_priced is None:
            object.__setattr__(self, "last_priced", {"buy": None, "sell": None})
        if self.last_requote_at is None:
            object.__setattr__(self, "last_requote_at", {"buy": 0.0, "sell": 0.0})
        if self.rails is None:
            object.__setattr__(self, "rails", {"buy": False, "sell": False})


def _key(asset_id: str) -> str:
    return f"close_gap_state:{asset_id}"


def _off(asset_id: str) -> CloseGapState:
    return CloseGapState(asset_id=asset_id)


def load_state(asset_id: str) -> CloseGapState:
    """Load persisted state; missing or unreadable means off.

    A persisted tick time is never trusted across a process start, so the
    loaded state always has ``last_tick_at=None`` and downtime is not counted.
    """
    try:
        raw = database.get_setting(_key(asset_id), None)
        if not raw:
            return _off(asset_id)
        data = json.loads(raw)
        state = data.get("state", "off")
        if state not in STATES:
            return _off(asset_id)
        last_priced = data.get("last_priced") or {}
        last_requote = data.get("last_requote_at") or {}
        rails = data.get("rails") or {}
        last_fill = data.get("last_fill")
        return CloseGapState(
            asset_id=asset_id,
            state=state,
            duration_seconds=float(data.get("duration_seconds", 0.0)),
            active_seconds=float(data.get("active_seconds", 0.0)),
            last_tick_at=None,
            last_fill=last_fill if isinstance(last_fill, dict) else None,
            last_priced={
                "buy": last_priced.get("buy"),
                "sell": last_priced.get("sell"),
            },
            last_requote_at={
                "buy": float(last_requote.get("buy", 0.0)),
                "sell": float(last_requote.get("sell", 0.0)),
            },
            rails={"buy": bool(rails.get("buy")), "sell": bool(rails.get("sell"))},
            updated_at=float(data.get("updated_at", 0.0)),
        )
    except Exception:
        return _off(asset_id)


def save_state(state: CloseGapState) -> bool:
    try:
        payload = {
            "state": state.state,
            "duration_seconds": state.duration_seconds,
            "active_seconds": state.active_seconds,
            "last_fill": state.last_fill,
            "last_priced": state.last_priced,
            "last_requote_at": state.last_requote_at,
            "rails": state.rails,
            "updated_at": state.updated_at,
        }
        return bool(database.set_setting(_key(state.asset_id), json.dumps(payload)))
    except Exception:
        return False


def start(asset_id: str, duration_seconds: float, *, now: float) -> CloseGapState:
    if not (0 < duration_seconds <= MAX_DURATION_SECONDS):
        raise ValueError(f"duration_seconds must be > 0 and <= {MAX_DURATION_SECONDS}")
    return CloseGapState(
        asset_id=asset_id,
        state="running",
        duration_seconds=float(duration_seconds),
        active_seconds=0.0,
        last_tick_at=now,
        updated_at=now,
    )


def resume(state: CloseGapState, *, now: float) -> CloseGapState:
    if state.state != "paused":
        return state
    return replace(state, state="running", last_tick_at=now, updated_at=now)


def stop(state: CloseGapState, *, now: float) -> CloseGapState:
    return CloseGapState(asset_id=state.asset_id, updated_at=now)


def progress(state: CloseGapState) -> Decimal:
    if state.duration_seconds <= 0:
        return Decimal(0)
    value = Decimal(str(state.active_seconds)) / Decimal(str(state.duration_seconds))
    return max(Decimal(0), min(Decimal(1), value))


def tick(
    state: CloseGapState, *, now: float, bot_running: bool, market_usable: bool
) -> CloseGapState:
    active = state.active_seconds
    if (
        state.state == "running"
        and bot_running
        and market_usable
        and state.last_tick_at is not None
    ):
        active += min(float(MAX_TICK_GAP_SECONDS), max(0.0, now - state.last_tick_at))
    new = replace(state, active_seconds=active, last_tick_at=now, updated_at=now)
    if new.state == "running" and progress(new) >= 1:
        new = replace(new, state="holding")
    return new


def record_inner_fill(
    state: CloseGapState, *, side: str, price: Decimal, at: float
) -> CloseGapState:
    if state.state not in ("running", "holding"):
        return state
    return replace(
        state,
        state="paused",
        last_fill={"side": side, "price": str(price), "at": at},
        updated_at=at,
    )


def market_usable(confidence) -> bool:
    if confidence is None or not getattr(confidence, "data_valid", False):
        return False
    codes = tuple(getattr(confidence, "reason_codes", ()) or ())
    return not any(code in codes for code in _HELD_REASONS)


def inner_targets(
    *,
    bid_edge: Decimal,
    ask_edge: Decimal,
    trusted_bid: Decimal,
    trusted_ask: Decimal,
    p: Decimal,
    min_spread_bps: Decimal,
    hard_min: Decimal,
    hard_max: Decimal,
) -> Tuple[Decimal, Decimal, dict]:
    floor = min_spread_bps / Decimal(10000)
    mid = (trusted_bid + trusted_ask) / 2
    buy = bid_edge + (mid * (1 - floor / 2) - bid_edge) * p
    sell = ask_edge - (ask_edge - mid * (1 + floor / 2)) * p
    # Never move away from the market: stay inside the outside edges.
    buy = max(buy, bid_edge)
    sell = min(sell, ask_edge)

    def _rail(b: Decimal, a: Decimal):
        rb = ra = False
        if hard_max > 0 and b > hard_max:
            b, rb = hard_max, True
        if hard_min > 0 and a < hard_min:
            a, ra = hard_min, True
        return b, a, rb, ra

    buy, sell, railed_buy, railed_sell = _rail(buy, sell)
    if buy >= sell:
        # Refuse the step; hold at the edges, still honouring the hard limits.
        buy, sell, railed_buy, railed_sell = _rail(bid_edge, ask_edge)
    return buy, sell, {"buy": railed_buy, "sell": railed_sell}


def with_rails(state: CloseGapState, rails: dict) -> CloseGapState:
    return replace(
        state, rails={"buy": bool(rails.get("buy")), "sell": bool(rails.get("sell"))}
    )


def with_priced(
    state: CloseGapState, side: str, price: Decimal, at: float
) -> CloseGapState:
    priced = dict(state.last_priced)
    priced[side] = str(price)
    requoted = dict(state.last_requote_at)
    requoted[side] = at
    return replace(state, last_priced=priced, last_requote_at=requoted)
